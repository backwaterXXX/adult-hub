"""Persisted resolver usage events: playback, prewarms, and internal scan traffic.

The in-memory playback-attempt panel and the per-container stdout logs reset
with every deploy, so usage statistics that matter have to live in the database.
Every resolver request that resolves or moves bytes lands here as one row --
client playback (including the direct :8090 path), prewarms, and the internal
scan traffic (artwork extraction, fingerprints, probes) -- with the client IP
where one exists and the bytes actually served.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from common import db
from resolver.playback_advice_scope import advice_session

logger = logging.getLogger("resolver.usage")

KIND_PLAYBACK = "playback"
KIND_PREWARM = "prewarm"
KIND_SCAN = "scan"

USAGE_EVENT_RETENTION_DAYS = 14
USAGE_MAX_RANGE_DAYS = 3650
# resolver_usage_events.detail is capped on write; the event-time load token has
# to fit inside the same budget or it truncates itself.
_DETAIL_COLUMN_LIMIT = 240
_PRUNE_EVERY_EVENTS = 512
PLAYBACK_QUALITY_RETENTION_DAYS = 14

#: Columns that hold a total since the session started.  Two reports of one session
#: repeat the same seconds, so a merge keeps the larger number and never adds them.
_QUALITY_TOTAL_COLUMNS = (
    "rebuffer_count", "rebuffer_duration_ms", "seek_resume_count", "seek_instant_count",
    "dropped_frames", "retry_count", "playback_duration_ms", "post_cancel_bytes",
)
#: Columns that state one measurement or one identity.  A later report may fill a value
#: nobody had stated, never replace a value that was: an unmeasured latency stays NULL
#: instead of being invented, and a measured one stays put.
_QUALITY_FACT_COLUMNS = (
    "first_frame_ms", "seek_resume_avg_ms", "bitrate_bps", "video_id", "client_platform",
    "error_category", "buffer_profile",
)

_events_since_prune = 0
_quality_events_since_prune = 0


def record_playback_quality_event(conn, *, session_id, device_id, client_ip, user_agent,
                                  started, first_frame_ms, rebuffer_count,
                                  rebuffer_duration_ms, seek_resume_count,
                                  seek_resume_avg_ms, seek_instant_count,
                                  dropped_frames, retry_count,
                                  video_id=None, client_platform=None,
                                  playback_duration_ms=None, post_cancel_bytes=None,
                                  error_category=None, buffer_profile=None,
                                  bitrate_bps=None) -> bool:
    """Store one bounded client quality summary, enriching a row a re-delivery meets.

    Returns ``True`` when the stored row now carries the report and ``False`` when the
    report was refused because it contradicts the row it collides with.

    ``(device_id, session_id)`` is one row, and that key is also the whole isolation
    rule: another device, another tab or another film never lands in this row.  What the
    released ``ON CONFLICT DO NOTHING`` did with a second report of the *same* session was
    to drop it, which is the defect a restart walks into: the report that arrives first
    is the one that survived, even when it was the poor one (a client that had measured
    nothing yet, or a queued request the browser replayed before the real summary), and
    every number the fuller report carried was lost while the route answered
    ``{"ok": true}``.  ``GREATEST``/``COALESCE`` keep the merge monotone instead:

    * a total since the session started is the larger of the two, never the sum, because
      both reports repeat the same seconds (``GREATEST`` skips ``NULL``, so an unmeasured
      column cannot erase a measured one);
    * a latency, a platform, a film or a profile is filled in only where none was stated,
      so no report can revert a measurement another one took;
    * ``started`` is the union of what was observed - a session that played once played.

    The row keeps the delivery stamp, the client IP and the user agent of the report that
    opened it, so a late re-delivery cannot re-date the session into another window.

    A report that names a *different* film or comes from a *different* platform than the
    row it collides with is not merged at all: that is another session wearing this one's
    identifier, and adding its buffered seconds here would invent a session that never
    happened.  Such a report is refused exactly as ``DO NOTHING`` refused it, and the
    client that sent a truthful, matching report is unaffected.
    """
    global _quality_events_since_prune
    stored = conn.execute(
        "INSERT INTO resolver_playback_quality_events "
        "(session_id, device_id, client_ip, user_agent, started, first_frame_ms, "
        "rebuffer_count, rebuffer_duration_ms, seek_resume_count, seek_resume_avg_ms, "
        "seek_instant_count, dropped_frames, retry_count, video_id, client_platform, "
        "playback_duration_ms, post_cancel_bytes, error_category, buffer_profile, bitrate_bps) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (device_id, session_id) DO UPDATE SET "
        "started = resolver_playback_quality_events.started OR EXCLUDED.started, "
        + ", ".join(
            f"{name} = GREATEST(resolver_playback_quality_events.{name}, EXCLUDED.{name})"
            for name in _QUALITY_TOTAL_COLUMNS)
        + ", "
        + ", ".join(
            f"{name} = COALESCE(resolver_playback_quality_events.{name}, EXCLUDED.{name})"
            for name in _QUALITY_FACT_COLUMNS)
        + " WHERE (resolver_playback_quality_events.video_id IS NULL OR "
        "EXCLUDED.video_id IS NULL OR resolver_playback_quality_events.video_id = "
        "EXCLUDED.video_id) AND (resolver_playback_quality_events.client_platform IS NULL "
        "OR EXCLUDED.client_platform IS NULL OR "
        "resolver_playback_quality_events.client_platform = EXCLUDED.client_platform) "
        "RETURNING session_id",
        (session_id, device_id or "", client_ip, user_agent, bool(started),
         first_frame_ms, rebuffer_count, rebuffer_duration_ms, seek_resume_count,
         seek_resume_avg_ms, seek_instant_count, dropped_frames, retry_count,
         video_id, client_platform, playback_duration_ms, post_cancel_bytes,
         error_category, buffer_profile, bitrate_bps),
    ).fetchone()
    _quality_events_since_prune += 1
    if _quality_events_since_prune >= _PRUNE_EVERY_EVENTS:
        _quality_events_since_prune = 0
        conn.execute(
            "DELETE FROM resolver_playback_quality_events "
            "WHERE ts < NOW() - (%s || ' days')::interval",
            (str(PLAYBACK_QUALITY_RETENTION_DAYS),),
        )
    return stored is not None


# ---------------------------------------------------------------------------
# In-playback progress samples (live telemetry)
# ---------------------------------------------------------------------------

# A sample series is ~100 rows per session where the released report is one, so it
# is kept for less time than the summary it accompanies. An incident is diagnosed
# within hours; the 14-day budget belongs to the per-session row, not to the series.
PLAYBACK_PROGRESS_RETENTION_DAYS = 7

_PROGRESS_COLUMNS = (
    "session_id", "device_id", "report_seq", "client_platform", "started",
    "first_frame_ms", "playback_duration_ms", "watched_duration_ms",
    "hidden_duration_ms", "rebuffer_count", "rebuffer_duration_ms",
    "stall_open_ms", "stall_cause", "stall_seek_ms", "stall_hidden_ms",
    "seek_resume_count", "seek_instant_count", "dropped_frames", "error_category",
)

_progress_events_since_prune = 0


def record_playback_progress_event(conn, *, session_id, device_id, report_seq, **values) -> bool:
    """Store one cumulative in-playback sample.

    Returns ``True`` when the row was written and ``False`` when a sample with the
    same ``(device_id, session_id, report_seq)`` is already stored. That primary key
    is the whole dedup rule: a client that retransmits a report (a retry, a browser
    replaying a queued ``keepalive`` request) asks the same sequence number a second
    time and writes nothing, so a retry can never add minutes or a session to an
    aggregate. Reordering needs no rule at all, because every sample repeats the
    totals since the session started and a reader takes the highest sequence number
    rather than summing the series.

    A quantity the player could not observe stays ``NULL`` (``values`` simply omits
    it); it is never written as a zero. This table has no ``client_ip``,
    ``user_agent`` or ``video_id`` column at all, so a progress row cannot carry one.
    """
    global _progress_events_since_prune
    params = [session_id, device_id or "", int(report_seq)]
    params += [values.get(name) for name in _PROGRESS_COLUMNS[3:]]
    stored = conn.execute(
        "INSERT INTO resolver_playback_progress_events ("
        + ", ".join(_PROGRESS_COLUMNS)
        + ") VALUES ("
        + ", ".join(["%s"] * len(_PROGRESS_COLUMNS))
        + ") ON CONFLICT (device_id, session_id, report_seq) DO NOTHING RETURNING report_seq",
        tuple(params),
    ).fetchone()
    _progress_events_since_prune += 1
    if _progress_events_since_prune >= _PRUNE_EVERY_EVENTS:
        _progress_events_since_prune = 0
        conn.execute(
            "DELETE FROM resolver_playback_progress_events "
            "WHERE ts < NOW() - (%s || ' days')::interval",
            (str(PLAYBACK_PROGRESS_RETENTION_DAYS),),
        )
    return stored is not None


def read_playback_progress_summary(conn, *, minutes: int = 60) -> dict:
    """Deduplicated view of what players are doing right now, per playback session.

    One row per ``(device_id, session_id)`` is what every number here counts, and the
    query is written so that this is structural rather than a convention:

    * ``newest`` collapses the session's samples column by column, taking from each
      column the value of the highest ``report_seq`` that actually *stated* it.  A
      session therefore contributes exactly one set of numbers whatever the order the
      samples arrived in, and a sample that measured nothing erases nothing: the
      released query took the whole newest row instead, so the first sparse sample of a
      restarted player - a wall clock and no observations yet - zeroed the watched,
      hidden and stall axes a fuller sample had already measured.  A total that a newer
      sample did state still overrules an older one, because ``report_seq`` orders what
      the client asserts, not what the network delivered last.  Nothing is summed, and
      no column is raised to a maximum either: a quantity is reported as the client
      last measured it;
    * the same ``newest`` row answers what is open *now* (``stall_open_ms``), taken from
      the highest ``report_seq`` NULL and all.  A viewer who seeked back on purpose
      closed that wait: the newest sample says so, and an older, larger stall must not
      be resurrected over it - which is why this one column has no ``FILTER``;
    * ``merged`` joins that sample to the released per-session report on the same key,
      so a finished session is counted once with the final numbers, and a session that
      never got to send its final report is counted once from its last sample;
    * cumulative counters are combined with ``GREATEST``, never summed, because the
      same 400 buffered seconds are present in every sample of the series.

    So ``sessions`` does not grow when a client retransmits, when samples arrive out
    of order, or when a session is present in both tables, and ``wall_duration_ms``
    is the watched wall clock of each session counted once.

    ``stalling_sessions`` and ``max_stall_open_ms`` are the exception, because an open
    stall is a claim about this second rather than about the session: a session the
    released report already sealed cannot still be waiting for a frame, and the wait it
    was stalling through is in ``rebuffer_duration_ms`` by the time that report lands.
    Every other number here reads the newest sample; these two read only sessions that
    have no final report, so the payload cannot call a session both closed and stalling.
    """
    window = str(max(1, min(int(minutes), 24 * 60)))
    row = conn.execute(
        # One row per session, built column by column out of that session's samples.
        # `array_agg(x ORDER BY report_seq DESC) FILTER (WHERE x IS NOT NULL))[1]` is the
        # newest sample that actually *stated* x, so a sparse sample - the first one after
        # a restart, which has a wall clock and no observations yet - cannot erase what an
        # earlier sample measured, while a total a newer sample did state still overrules
        # an older one and nothing is ever added up.  `stall_open_ms` is the exception: it
        # answers what the viewer is waiting for *now*, so it comes from the newest sample
        # NULL and all, and a seek that closed a wait stays closed.
        "WITH newest AS ("
        "  SELECT device_id, session_id, MAX(ts) AS ts,"
        "         (array_agg(playback_duration_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE playback_duration_ms IS NOT NULL))[1]"
        "             AS playback_duration_ms,"
        "         (array_agg(watched_duration_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE watched_duration_ms IS NOT NULL))[1]"
        "             AS watched_duration_ms,"
        "         (array_agg(hidden_duration_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE hidden_duration_ms IS NOT NULL))[1]"
        "             AS hidden_duration_ms,"
        "         (array_agg(rebuffer_count ORDER BY report_seq DESC)"
        "          FILTER (WHERE rebuffer_count IS NOT NULL))[1] AS rebuffer_count,"
        "         (array_agg(rebuffer_duration_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE rebuffer_duration_ms IS NOT NULL))[1]"
        "             AS rebuffer_duration_ms,"
        "         (array_agg(stall_seek_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE stall_seek_ms IS NOT NULL))[1] AS stall_seek_ms,"
        "         (array_agg(stall_hidden_ms ORDER BY report_seq DESC)"
        "          FILTER (WHERE stall_hidden_ms IS NOT NULL))[1] AS stall_hidden_ms,"
        "         (array_agg(seek_resume_count ORDER BY report_seq DESC)"
        "          FILTER (WHERE seek_resume_count IS NOT NULL))[1] AS seek_resume_count,"
        "         (array_agg(seek_instant_count ORDER BY report_seq DESC)"
        "          FILTER (WHERE seek_instant_count IS NOT NULL))[1] AS seek_instant_count,"
        "         (array_agg(dropped_frames ORDER BY report_seq DESC)"
        "          FILTER (WHERE dropped_frames IS NOT NULL))[1] AS dropped_frames,"
        "         (array_agg(stall_open_ms ORDER BY report_seq DESC))[1] AS stall_open_ms"
        "  FROM resolver_playback_progress_events"
        "  WHERE ts >= NOW() - (%s || ' minutes')::interval"
        "  GROUP BY device_id, session_id"
        "), completed AS ("
        "  SELECT device_id, session_id, playback_duration_ms, rebuffer_count,"
        "         rebuffer_duration_ms, seek_resume_count, seek_instant_count,"
        "         dropped_frames"
        "  FROM resolver_playback_quality_events"
        "  WHERE ts >= NOW() - (%s || ' minutes')::interval"
        "), merged AS ("
        "  SELECT n.device_id, n.session_id, (c.session_id IS NOT NULL) AS completed,"
        "         COALESCE(c.playback_duration_ms, n.playback_duration_ms) AS wall_ms,"
        "         n.watched_duration_ms AS watched_ms, n.hidden_duration_ms AS hidden_ms,"
        "         n.stall_open_ms, n.stall_seek_ms AS seek_ms,"
        "         n.stall_hidden_ms AS hidden_stall_ms,"
        "         GREATEST(c.rebuffer_count, n.rebuffer_count) AS rebuffer_count,"
        "         GREATEST(c.rebuffer_duration_ms, n.rebuffer_duration_ms) AS rebuffer_ms,"
        "         GREATEST(c.seek_resume_count, n.seek_resume_count) AS seek_resume_count,"
        "         GREATEST(c.dropped_frames, n.dropped_frames) AS dropped_frames"
        "  FROM newest n LEFT JOIN completed c USING (device_id, session_id)"
        "  UNION ALL"
        "  SELECT c.device_id, c.session_id, TRUE, c.playback_duration_ms,"
        "         NULL, NULL, NULL, NULL, NULL, c.rebuffer_count, c.rebuffer_duration_ms,"
        "         c.seek_resume_count, c.dropped_frames"
        "  FROM completed c WHERE NOT EXISTS ("
        "    SELECT 1 FROM newest n WHERE n.device_id = c.device_id"
        "      AND n.session_id = c.session_id)"
        ") SELECT COUNT(*), COUNT(*) FILTER (WHERE completed),"
        # A sealed session's open stall is not a stall of the delivery: the final report
        # closed the window and charged it to rebuffer_duration_ms, so counting it here
        # would say "stalling now" about a film that already ended.
        "       COUNT(*) FILTER (WHERE stall_open_ms IS NOT NULL AND NOT completed),"
        "       COALESCE(SUM(wall_ms), 0), COALESCE(SUM(watched_ms), 0),"
        "       COALESCE(SUM(hidden_ms), 0), COALESCE(SUM(rebuffer_count), 0),"
        "       COALESCE(SUM(rebuffer_ms), 0), COALESCE(SUM(seek_ms), 0),"
        "       COALESCE(SUM(hidden_stall_ms), 0),"
        # Delivery is the buffering a viewer could actually see: hidden-tab waiting is
        # the one part of rebuffer_duration_ms that is not a fault of the delivery, and
        # the client reports it as a subset of that same column.  Seek waiting lives on
        # its own axis and is never subtracted here, so a slow seek cannot hide a buffer
        # (and does not count as one).  Clamped per session, before the sum.
        "       COALESCE(SUM(GREATEST(0, COALESCE(rebuffer_ms, 0)"
        "                             - COALESCE(hidden_stall_ms, 0))), 0),"
        "       COALESCE(SUM(seek_resume_count), 0), COALESCE(SUM(dropped_frames), 0),"
        "       MAX(stall_open_ms) FILTER (WHERE NOT completed),"
        "       (SELECT COUNT(*) FROM resolver_playback_progress_events"
        "        WHERE ts >= NOW() - (%s || ' minutes')::interval),"
        "       (SELECT EXTRACT(EPOCH FROM NOW() - MAX(ts)) FROM newest)"
        " FROM merged",
        (window, window, window),
    ).fetchone()
    (sessions, completed, stalling, wall_ms, watched_ms, hidden_ms, rebuffer_count,
     rebuffer_ms, seek_ms, hidden_stall_ms, delivery_ms, seek_resume_count,
     dropped_frames, max_stall_open_ms, samples, newest_age) = row
    stalling = int(stalling or 0)
    return {
        "window_minutes": int(window),
        # Distinct sessions, counted once each - see the docstring.
        "sessions": int(sessions or 0),
        "completed_sessions": int(completed or 0),
        # Reported while playing: no final summary exists for these yet.
        "open_sessions": int(sessions or 0) - int(completed or 0),
        "stalling_sessions": stalling,
        # Raw series length, kept beside `sessions` so a reader can see that the
        # aggregate collapsed it instead of summing it.
        "samples": int(samples or 0),
        "newest_sample_age_seconds": round(float(newest_age), 1) if newest_age is not None else None,
        "wall_duration_ms": int(wall_ms or 0),
        "watched_duration_ms": int(watched_ms or 0),
        "hidden_duration_ms": int(hidden_ms or 0),
        "rebuffer_count": int(rebuffer_count or 0),
        "rebuffer_duration_ms": int(rebuffer_ms or 0),
        # Stall attribution, on three axes that are never added together: seek resumes,
        # buffering the viewer watched, and the hidden-tab part of that buffering.
        "stall_seek_ms": int(seek_ms or 0),
        "stall_hidden_ms": int(hidden_stall_ms or 0),
        # Per-session remainder, so one session's hidden waiting cannot cancel another
        # session's visible buffer stall.
        "stall_delivery_ms": int(delivery_ms or 0),
        "seek_resume_count": int(seek_resume_count or 0),
        "dropped_frames": int(dropped_frames or 0),
        "max_stall_open_ms": int(max_stall_open_ms) if max_stall_open_ms is not None else None,
    }


def _event_load_detail(kind, status, detail):
    """Annotate a *successful* playback/prewarm event with the server load available
    at event time, plus the governor's queue dimension when it named any group.  Kept
    additive and non-personal, on an existing column, so no migration is needed and
    error-reason aggregation (status>=400) is untouched.
    """
    try:
        if kind not in (KIND_PLAYBACK, KIND_PREWARM):
            return detail
        if int(status) >= 400:
            return detail
        from common.adaptive_throttle import get_default_governor
        from resolver.playback_session_diagnostics import (
            _EVENT_LOAD_MARKER,
            build_event_load_token,
            build_event_queue_token,
        )
        if detail and _EVENT_LOAD_MARKER in str(detail):
            # Already annotated - a streamed response samples the load when its body
            # starts, and the insert must not pay for a second snapshot.
            return detail
        snap = get_default_governor().snapshot()
        token = build_event_load_token(
            {k: snap.get(k) for k in ("level", "cpu_utilization", "memory_utilization")}
        )
        if not token:
            return detail
        # The insert below caps `detail` at the same limit; if the token did not
        # fit inside it, its own tail (the UTC timestamp) would be sliced off.
        # `str(detail)[:240]` must fit the token: the insert applies the same cap
        # (below) and a fixed base budget would slice the token's own timestamp off.
        if len(token) > _DETAIL_COLUMN_LIMIT:
            return detail
        queue_token = build_event_queue_token(
            {k: snap.get(k) for k in ("level", "deferred_groups")}
        )
        if len(queue_token) > _DETAIL_COLUMN_LIMIT - len(token):
            # The load record is the one every reader already parses: a queue token that
            # cannot fit beside it is dropped rather than shortening it.
            queue_token = ""
        # Written ahead of the load token so the published `srv1:` shape keeps ending the row.
        base = str(detail)[:_DETAIL_COLUMN_LIMIT - len(token) - len(queue_token)] if detail else ""
        return base + queue_token + token
    except Exception:
        # Diagnostics must never break the request it belongs to.
        return detail


def _insert_event(kind, video_id, status, *, client_ip=None, user_agent=None,
                  bytes_sent=0, detail=None, device_id=None, start_ms=None,
                  playback_session_id=None) -> None:
    global _events_since_prune
    conn = None
    detail = _event_load_detail(kind, status, detail)
    try:
        conn = db.connect()
        conn.execute(
            "INSERT INTO resolver_usage_events "
            "(kind, video_id, client_ip, user_agent, status, bytes_sent, detail, device_id, start_ms, playback_session_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (str(kind), str(video_id), client_ip, user_agent,
             int(status), int(bytes_sent),
             str(detail)[:_DETAIL_COLUMN_LIMIT] if detail else detail, device_id or "",
             int(start_ms) if start_ms is not None else None,
             playback_session_id),
        )
        _events_since_prune += 1
        if _events_since_prune >= _PRUNE_EVERY_EVENTS:
            _events_since_prune = 0
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (0xAD017BEE,))
            conn.execute(
                "WITH moved AS (DELETE FROM resolver_usage_events "
                "WHERE ts < ((NOW() AT TIME ZONE 'UTC')::date - %s)::timestamp AT TIME ZONE 'UTC' "
                "RETURNING ts, kind, video_id, client_ip, user_agent, status, bytes_sent, device_id) "
                "INSERT INTO resolver_usage_daily "
                "(day, kind, video_id, client_ip, user_agent, status, device_id, requests, bytes_sent, last_seen) "
                "SELECT (ts AT TIME ZONE 'UTC')::date, kind, video_id, COALESCE(client_ip, ''), "
                "COALESCE(user_agent, ''), status, device_id, COUNT(*), SUM(bytes_sent), MAX(ts) FROM moved "
                "GROUP BY 1, 2, 3, 4, 5, 6, 7 "
                "ON CONFLICT (day, kind, video_id, client_ip, user_agent, status, device_id) DO UPDATE SET "
                "requests = resolver_usage_daily.requests + EXCLUDED.requests, "
                "bytes_sent = resolver_usage_daily.bytes_sent + EXCLUDED.bytes_sent, "
                "last_seen = GREATEST(resolver_usage_daily.last_seen, EXCLUDED.last_seen)",
                (USAGE_EVENT_RETENTION_DAYS,),
            )
        conn.commit()
    except Exception:
        # Usage statistics must never break playback; drop the row instead.
        logger.debug("Could not record usage event for %s", video_id, exc_info=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def record_usage_event(kind, video_id, status, *, client_ip=None, user_agent=None,
                       bytes_sent=0, detail=None, device_id=None, start_ms=None,
                       playback_session_id=None) -> None:
    """Fire-and-forget event insert; safe to call from request handlers."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _insert_event(kind, video_id, status, client_ip=client_ip, user_agent=user_agent,
                      bytes_sent=bytes_sent, detail=detail, device_id=device_id,
                      start_ms=start_ms, playback_session_id=playback_session_id)
        return
    # A dangling task is fine: _insert_event swallows its own failures.
    asyncio.create_task(asyncio.to_thread(
        _insert_event, kind, video_id, status, client_ip=client_ip,
        user_agent=user_agent, bytes_sent=bytes_sent, detail=detail, device_id=device_id,
        start_ms=start_ms, playback_session_id=playback_session_id,
    ))


def client_from_request(request) -> tuple:
    """Return (client_ip, user_agent) for a request, preferring X-Forwarded-For."""
    try:
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        ip = forwarded or (request.client.host if request.client else None)
        user_agent = (request.headers.get("user-agent") or "").strip()[:250] or None
        device_name = getattr(getattr(request, "state", None), "usage_device_name", None)
        if device_name:
            user_agent = f"{device_name} · {user_agent}" if user_agent else str(device_name)
    except Exception:
        # Requests from tests or odd clients can lack a headers scope; usage
        # statistics must never break the response they belong to.
        return None, None
    return ip or None, user_agent


def _chunk_length(chunk) -> int:
    try:
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            return len(chunk)
        return len(str(chunk).encode("utf-8", errors="replace"))
    except Exception:
        return 0


def bind_playback_session_id(request) -> str | None:
    """Adopt the session the client reported for this request, once and at most once.

    Rows used to be linked only when the byte-moving part of the proxy had already
    annotated the request, so a response that never reaches it -- a HEAD range probe,
    a buffered pre-play error, a source served without the download stream -- lost the
    link even though the client had sent it. Binding here means every row of one
    request says the same thing, whoever wrote it.

    The accepted shape is the shipped one from `playback_advice_scope`: the advice route,
    the stream route and the usage row cannot disagree about what one session is.
    """
    state = getattr(request, "state", None)
    bound = getattr(state, "playback_session_id", None) if state is not None else None
    if bound:
        return str(bound)
    try:
        # A request whose scope cannot even answer for headers must still book its row,
        # so a broken `headers` property is a missing session and never an error path.
        headers = getattr(request, "headers", None)
        raw = advice_session(headers) if headers is not None else None
    except Exception:
        return None
    if not raw:
        return None
    try:
        state.playback_session_id = raw
    except Exception:
        # A request without a writable state still books its own rows correctly.
        pass
    return raw


def record_stream_usage(request, response, *, kind, video_id, status=None, detail=None) -> None:
    """Record one response, counting the bytes a streaming body actually serves."""
    client_ip, user_agent = client_from_request(request)
    device_id = getattr(getattr(request, "state", None), "usage_device_id", None)
    playback_session_id = bind_playback_session_id(request)
    session_extra = {"playback_session_id": playback_session_id} if playback_session_id else {}
    status = response.status_code if status is None else int(status)
    body = getattr(response, "body_iterator", None)
    if body is None:
        body_bytes = getattr(response, "body", None)
        record_usage_event(kind, video_id, status, client_ip=client_ip,
                           user_agent=user_agent,
                           bytes_sent=len(body_bytes) if isinstance(body_bytes, (bytes, bytearray)) else 0,
                           detail=detail, device_id=device_id,
                           start_ms=_elapsed_ms(request), **session_extra)
        return

    # The event row is written when the body ends, so the load record has to be
    # sampled now: built in the finally it would describe the end of a long Range
    # response instead of the state the viewer started the response against.
    detail = _event_load_detail(kind, status, detail)

    async def _counting(iterator):
        served = 0
        first_ms = None
        try:
            async for chunk in iterator:
                if first_ms is None:
                    first_ms = _elapsed_ms(request)
                served += _chunk_length(chunk)
                yield chunk
        finally:
            record_usage_event(kind, video_id, status, client_ip=client_ip,
                               user_agent=user_agent, bytes_sent=served, detail=detail,
                               device_id=device_id, start_ms=first_ms, **session_extra)

    response.body_iterator = _counting(body)


def _elapsed_ms(request) -> int | None:
    """Milliseconds from the handler start to now; None without a start mark."""
    start = getattr(getattr(request, "state", None), "usage_start", None)
    if start is None:
        return None
    return max(0, round((time.monotonic() - start) * 1000))


def _client_breakdown(conn, window: str) -> list:
    """Per client: totals plus a per-kind split and the last seen timestamp."""
    rows = conn.execute(
        "SELECT COALESCE(client_ip, 'unknown'), COALESCE(user_agent, ''), kind, "
        "SUM(requests), COALESCE(SUM(bytes_sent), 0), MAX(last_seen)::text, device_id "
        # This table describes real clients only; internal scans have no
        # meaningful client identity and stay out even when charts show them.
        + _usage_source() + " GROUP BY 1, 2, 3, 7",
        (window, window),
    ).fetchall()
    clients = {}
    for client_ip, user_agent, kind, requests, bytes_sent, last_seen, device_id in rows:
        if device_id == "default-device":
            client_key = ("legacy", client_ip)
            device_id = None
        else:
            client_key = ("device", device_id) if device_id else (client_ip, user_agent)
        entry = clients.setdefault(client_key, {
            "client_ip": client_ip, "user_agent": user_agent or None, "device_id": device_id or None,
            "requests": 0, "bytes": 0, "last_seen": None, "kinds": {},
        })
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
        if last_seen and (entry["last_seen"] is None or last_seen > entry["last_seen"]):
            entry["last_seen"] = last_seen
            entry["client_ip"] = client_ip
            if user_agent:
                entry["user_agent"] = user_agent
        if user_agent and not entry["user_agent"]:
            entry["user_agent"] = user_agent
        existing = entry["kinds"].setdefault(kind, {"requests": 0, "bytes": 0})
        existing["requests"] += int(requests)
        existing["bytes"] += int(bytes_sent)
    ordered = sorted(clients.values(), key=lambda item: (-item["bytes"], -item["requests"]))[:15]
    _add_client_usernames(conn, ordered)
    return ordered


def _add_client_usernames(conn, ordered):
    device_ids = {row["device_id"] for row in ordered if row["device_id"]}
    users = _client_usernames(conn, device_ids)
    for row in ordered:
        username = users.get(row["device_id"])
        if username:
            row["username"] = username


def _client_usernames(conn, device_ids: set[str]) -> dict[str, str]:
    if not device_ids:
        return {}
    sessions = conn.execute(
        "SELECT s.id, s.device_id, u.username FROM client_sessions s "
        "JOIN client_users u ON u.id = s.user_id "
        "WHERE s.device_id = ANY(%s) OR s.device_id IN ('', 'default-device')",
        (list(device_ids),),
    ).fetchall()
    users: dict[str, set[str]] = {}
    for session_id, device_id, username in sessions:
        if not device_id or device_id == "default-device":
            device_id = f"session:{hashlib.sha256(session_id.encode()).hexdigest()}"
        if device_id in device_ids:
            users.setdefault(device_id, set()).add(username)
    return {device_id: next(iter(names)) for device_id, names in users.items() if len(names) == 1}


def _usage_platform(user_agent: str) -> str:
    agent = (user_agent or "").casefold()
    if "web player" in agent or "adult hub web" in agent:
        return "web"
    if any(token in agent for token in (
        "adult hub tv", "android tv", "google tv", "fire tv", "smart tv", "tcl ",
        "roku", "bravia", "nvidia shield", "television",
    )):
        return "tv"
    if any(token in agent for token in (
        "adult hub mobile", "android mobile", "iphone", "ipad", "ipod", "mobile safari",
    )) or " mobile" in agent:
        return "mobile"
    if "adult hub desktop" in agent or "desktop" in agent:
        return "desktop"
    if any(token in agent for token in ("mozilla/", "chrome/", "safari/", "firefox/", "edg/")):
        return "web"
    return "other"


def _chart_rows(conn, rows, time_key: str) -> list[dict]:
    device_ids = {
        row[4] for row in rows
        if row[4] and row[4] != "default-device"
    }
    usernames = _client_usernames(conn, device_ids)
    totals = {}
    for period, kind, channel, user_agent, device_id, requests, bytes_sent in rows:
        username = usernames.get(device_id)
        platform = _usage_platform(user_agent)
        key = (period, kind, username, platform, channel)
        entry = totals.setdefault(key, {"requests": 0, "bytes": 0})
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
    ordered = sorted(totals.items(), key=lambda item: (
        item[0][0], item[0][1], item[0][2] or "", item[0][3], item[0][4].casefold(),
    ))
    return [
        {time_key: period, "kind": kind, "username": username, "platform": platform,
         "channel": channel, **values}
        for (period, kind, username, platform, channel), values in ordered
    ]


def _usage_series_rows(rows, time_key: str) -> list[dict]:
    totals = {}
    for period, kind, _channel, _user_agent, _device_id, requests, bytes_sent in rows:
        entry = totals.setdefault((period, kind), {"requests": 0, "bytes": 0})
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
    return [
        {time_key: period, "kind": kind, **values}
        for (period, kind), values in sorted(totals.items())
    ]


def _weekday_hour_chart_rows(conn, rows) -> list[dict]:
    device_ids = {
        row[5] for row in rows
        if row[5] and row[5] != "default-device"
    }
    usernames = _client_usernames(conn, device_ids)
    totals = {}
    for weekday, hour, kind, channel, user_agent, device_id, requests, bytes_sent in rows:
        username = usernames.get(device_id)
        platform = _usage_platform(user_agent)
        key = (int(weekday), int(hour), kind, username, platform, channel)
        entry = totals.setdefault(key, {"requests": 0, "bytes": 0})
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
    return [
        {"weekday": weekday, "hour": hour, "kind": kind, "username": username,
         "platform": platform, "channel": channel, **values}
        for (weekday, hour, kind, username, platform, channel), values in sorted(
            totals.items(),
            key=lambda item: (
                item[0][0], item[0][1], item[0][2], item[0][3] or "",
                item[0][4], item[0][5].casefold(),
            ),
        )
    ]


def _hour_of_day_rows(weekday_hour_rows) -> list[tuple]:
    totals = {}
    for _weekday, hour, kind, channel, user_agent, device_id, requests, bytes_sent in weekday_hour_rows:
        key = (int(hour), kind, channel, user_agent, device_id)
        entry = totals.setdefault(key, {"requests": 0, "bytes": 0})
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
    return [
        (*key, values["requests"], values["bytes"])
        for key, values in sorted(totals.items(), key=lambda item: (
            item[0][0], item[0][1], item[0][2].casefold(), item[0][3], item[0][4],
        ))
    ]


def _usage_source(*, include_internal: bool = False) -> str:
    # System scans are the overwhelming majority of events in production.
    # Keep them out of the default summary at the SQL boundary so every
    # aggregate can use the existing (kind, ts) index instead of scanning the
    # whole 14-day event table and discarding scans in the browser.
    kind_filter = "" if include_internal else " AND kind IN ('playback', 'prewarm')"
    return (
        "FROM (SELECT ts, kind, video_id, client_ip, user_agent, status, bytes_sent, "
        "1::bigint AS requests, ts AS last_seen, device_id, detail FROM resolver_usage_events "
        "WHERE ts >= ((NOW() AT TIME ZONE 'UTC')::date - (%s::int - 1))::timestamp AT TIME ZONE 'UTC'"
        + kind_filter + " "
        "UNION ALL SELECT day::timestamp AT TIME ZONE 'UTC', kind, video_id, NULLIF(client_ip, ''), "
        "NULLIF(user_agent, ''), status, bytes_sent, requests, last_seen, device_id, "
        "NULL::text AS detail FROM resolver_usage_daily "
        "WHERE day >= (NOW() AT TIME ZONE 'UTC')::date - (%s::int - 1)"
        + kind_filter + ") usage"
    )


def _playback_quality(conn) -> tuple[dict, list[dict]]:
    days = str(PLAYBACK_QUALITY_RETENTION_DAYS)
    where = "WHERE ts >= NOW() - (%s || ' days')::interval"
    summary = conn.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE started), "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY first_frame_ms) "
        "FILTER (WHERE first_frame_ms IS NOT NULL), "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY first_frame_ms) "
        "FILTER (WHERE first_frame_ms IS NOT NULL), "
        "COALESCE(SUM(rebuffer_count), 0), COALESCE(SUM(rebuffer_duration_ms), 0), "
        "COALESCE(SUM(seek_resume_count), 0), "
        "SUM(seek_resume_avg_ms::numeric * seek_resume_count) "
        "/ NULLIF(SUM(seek_resume_count), 0), "
        "COALESCE(SUM(seek_instant_count), 0), COALESCE(SUM(dropped_frames), 0), "
        "COALESCE(SUM(retry_count), 0) "
        "FROM resolver_playback_quality_events " + where,
        (days,),
    ).fetchone()
    devices = conn.execute(
        "SELECT COALESCE(NULLIF(user_agent, ''), NULLIF(device_id, ''), 'Unknown device'), "
        "COUNT(*), COUNT(*) FILTER (WHERE started), "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY first_frame_ms) "
        "FILTER (WHERE first_frame_ms IS NOT NULL), "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY first_frame_ms) "
        "FILTER (WHERE first_frame_ms IS NOT NULL), "
        "COALESCE(SUM(rebuffer_count), 0), COALESCE(SUM(rebuffer_duration_ms), 0), "
        "COALESCE(SUM(seek_resume_count), 0), "
        "SUM(seek_resume_avg_ms::numeric * seek_resume_count) "
        "/ NULLIF(SUM(seek_resume_count), 0), "
        "COALESCE(SUM(seek_instant_count), 0), COALESCE(SUM(dropped_frames), 0), "
        "COALESCE(SUM(retry_count), 0) "
        "FROM resolver_playback_quality_events " + where +
        " GROUP BY 1, device_id ORDER BY COUNT(*) DESC LIMIT 20",
        (days,),
    ).fetchall()

    def values(row) -> dict:
        return {
            "sessions": int(row[0]),
            "started_sessions": int(row[1]),
            "first_frame_p50_ms": int(row[2]) if row[2] is not None else None,
            "first_frame_p95_ms": int(row[3]) if row[3] is not None else None,
            "rebuffer_count": int(row[4]),
            "rebuffer_duration_ms": int(row[5]),
            "seek_resume_count": int(row[6]),
            "seek_resume_avg_ms": int(row[7]) if row[7] is not None else None,
            "seek_instant_count": int(row[8]),
            "dropped_frames": int(row[9]),
            "retry_count": int(row[10]),
        }

    return values(summary), [
        {"device": row[0], **values(row[1:])} for row in devices
    ]


def usage_summary(conn, *, days: int = 14, include_internal: bool = True) -> dict:
    """Aggregate the retained events by day, hour, kind, client, and video."""
    # Imported here, not at module scope: the provider samples live in the resolver
    # process only, and this module must keep importing without pulling resolver
    # code into whatever hosts it.
    from resolver.source_quality import telegram_source_summary

    window = str(max(1, min(int(days), USAGE_MAX_RANGE_DAYS)))
    chart_by_day = conn.execute(
        "SELECT to_char(usage.ts AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day, usage.kind, "
        "COALESCE(NULLIF(v.channel_name, ''), 'unknown') AS channel, "
        "COALESCE(usage.user_agent, ''), COALESCE(usage.device_id, ''), "
        "SUM(usage.requests) AS requests, COALESCE(SUM(usage.bytes_sent), 0) AS bytes "
        + _usage_source(include_internal=include_internal) + " LEFT JOIN videos v ON v.id = usage.video_id "
        "GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5",
        (window, window),
    ).fetchall()
    by_kind = conn.execute(
        "SELECT kind, SUM(requests) AS requests, COALESCE(SUM(bytes_sent), 0) AS bytes "
        + _usage_source(include_internal=include_internal) + " GROUP BY 1 ORDER BY bytes DESC",
        (window, window),
    ).fetchall()
    by_hour = conn.execute(
        "SELECT to_char(date_trunc('hour', usage.ts), 'YYYY-MM-DD\"T\"HH24') AS hour, usage.kind, "
        "COALESCE(NULLIF(v.channel_name, ''), 'unknown') AS channel, "
        "COALESCE(usage.user_agent, ''), COALESCE(usage.device_id, ''), "
        "COUNT(*) AS requests, COALESCE(SUM(usage.bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events usage LEFT JOIN videos v ON v.id = usage.video_id "
        "WHERE usage.ts >= NOW() - interval '48 hours' "
        + ("" if include_internal else "AND usage.kind IN ('playback', 'prewarm') ")
        + "GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2, 3, 4, 5",
    ).fetchall()
    heatmap_days = min(int(window), USAGE_EVENT_RETENTION_DAYS)
    weekday_hour = conn.execute(
        "SELECT EXTRACT(ISODOW FROM (usage.ts AT TIME ZONE 'UTC'))::int AS weekday, "
        "EXTRACT(hour FROM (usage.ts AT TIME ZONE 'UTC'))::int AS hour, usage.kind, "
        "COALESCE(NULLIF(v.channel_name, ''), 'unknown') AS channel, "
        "COALESCE(usage.user_agent, ''), COALESCE(usage.device_id, ''), "
        "COUNT(*) AS requests, COALESCE(SUM(usage.bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events usage LEFT JOIN videos v ON v.id = usage.video_id "
        "WHERE usage.ts >= NOW() - (%s || ' days')::interval "
        + ("" if include_internal else "AND usage.kind IN ('playback', 'prewarm') ")
        + "GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 1, 2, 3, 4, 5, 6",
        (str(heatmap_days),),
    ).fetchall()
    hour_of_day = _hour_of_day_rows(weekday_hour)
    by_video = conn.execute(
        "SELECT usage.video_id, COALESCE(v.title, '') AS title, SUM(usage.requests) AS requests, "
        "COALESCE(SUM(usage.bytes_sent), 0) AS bytes, MAX(usage.last_seen)::text AS last_seen "
        + _usage_source(include_internal=include_internal) + " LEFT JOIN videos v ON v.id = usage.video_id "
        "WHERE usage.kind = %s GROUP BY 1, 2 ORDER BY bytes DESC, requests DESC LIMIT 10",
        (window, window, KIND_PLAYBACK),
    ).fetchall()
    errors = conn.execute(
        "SELECT status, kind, COALESCE(NULLIF(detail, ''), 'unknown') AS reason, SUM(requests) AS requests "
        + _usage_source(include_internal=include_internal) + " WHERE status >= 400 "
        "GROUP BY 1, 2, 3 ORDER BY requests DESC LIMIT 12",
        (window, window),
    ).fetchall()
    by_channel = conn.execute(
        "SELECT COALESCE(NULLIF(v.channel_name, ''), 'unknown') AS channel, "
        "SUM(usage.requests) AS requests, COALESCE(SUM(usage.bytes_sent), 0) AS bytes "
        + _usage_source(include_internal=include_internal) + " LEFT JOIN videos v ON v.id = usage.video_id "
        "WHERE usage.kind = %s GROUP BY 1 ORDER BY bytes DESC, requests DESC LIMIT 10",
        (window, window, KIND_PLAYBACK),
    ).fetchall()
    start_time = conn.execute(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY start_ms), "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY start_ms), COUNT(*) "
        "FROM resolver_usage_events WHERE kind = %s AND status < 400 AND start_ms IS NOT NULL "
        "AND ts >= ((NOW() AT TIME ZONE 'UTC')::date - (%s::int - 1))::timestamp AT TIME ZONE 'UTC'",
        (KIND_PLAYBACK, str(min(int(window), USAGE_EVENT_RETENTION_DAYS))),
    ).fetchone()
    quality_summary, quality_by_device = _playback_quality(conn)
    chart_day_rows = _chart_rows(conn, chart_by_day, "day")
    chart_hour_rows = _chart_rows(conn, by_hour, "hour")
    chart_hour_of_day_rows = _chart_rows(conn, hour_of_day, "hour")
    heatmap_rows = _weekday_hour_chart_rows(conn, weekday_hour)
    usage_day_rows = _usage_series_rows(chart_by_day, "day")
    usage_hour_rows = _usage_series_rows(by_hour, "hour")
    usage_hour_of_day_rows = _usage_series_rows(hour_of_day, "hour")
    return {
        "days": int(window),
        "quality_days": PLAYBACK_QUALITY_RETENTION_DAYS,
        "charts": {
            "by_day": chart_day_rows,
            "by_hour": chart_hour_rows,
            "hour_of_day": chart_hour_of_day_rows,
            "weekday_hour": heatmap_rows,
        },
        "heatmap_days": heatmap_days,
        "chart_users": sorted({
            row["username"] for row in chart_day_rows
            if row["username"] and row["kind"] != KIND_SCAN
        }, key=str.casefold),
        "chart_channels": sorted({
            row["channel"] for row in chart_day_rows if row["kind"] != KIND_SCAN
        }, key=str.casefold),
        "by_day": usage_day_rows,
        "by_kind": [
            {"kind": row[0], "requests": int(row[1]), "bytes": int(row[2])}
            for row in by_kind
        ],
        "by_client": _client_breakdown(conn, window),
        "by_hour": usage_hour_rows,
        "hour_of_day": usage_hour_of_day_rows,
        "by_video": [
            {"video_id": row[0], "title": row[1], "requests": int(row[2]),
             "bytes": int(row[3]), "last_seen": row[4]}
            for row in by_video
        ],
        "by_channel": [
            {"channel": row[0], "requests": int(row[1]), "bytes": int(row[2])}
            for row in by_channel
        ],
        "start_time": {
            "p50": int(start_time[0]) if start_time[0] is not None else None,
            "p95": int(start_time[1]) if start_time[1] is not None else None,
            "samples": int(start_time[2]),
        },
        "quality_summary": quality_summary,
        "quality_by_device": quality_by_device,
        "errors": [
            {"status": int(row[0]), "kind": row[1], "reason": row[2], "requests": int(row[3])}
            for row in errors
        ],
        # Provider-side quality, from counters this process already keeps: no query,
        # and deliberately window-scoped, so it explains the current resolver rather
        # than the requested `days` range. Carries its own age and coverage.
        "telegram_source": telegram_source_summary(),
    }
