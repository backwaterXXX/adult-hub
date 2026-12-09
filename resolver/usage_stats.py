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
import logging

from common import db

logger = logging.getLogger("resolver.usage")

KIND_PLAYBACK = "playback"
KIND_PREWARM = "prewarm"
KIND_SCAN = "scan"

USAGE_EVENT_RETENTION_DAYS = 90
_PRUNE_EVERY_EVENTS = 512

_events_since_prune = 0


def _insert_event(kind, video_id, status, *, client_ip=None, user_agent=None,
                  bytes_sent=0, detail=None) -> None:
    global _events_since_prune
    conn = None
    try:
        conn = db.connect()
        conn.execute(
            "INSERT INTO resolver_usage_events "
            "(kind, video_id, client_ip, user_agent, status, bytes_sent, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (str(kind), str(video_id), client_ip, user_agent,
             int(status), int(bytes_sent), detail),
        )
        _events_since_prune += 1
        if _events_since_prune >= _PRUNE_EVERY_EVENTS:
            _events_since_prune = 0
            conn.execute(
                "DELETE FROM resolver_usage_events "
                "WHERE ts < NOW() - (%s || ' days')::interval",
                (str(USAGE_EVENT_RETENTION_DAYS),),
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
                       bytes_sent=0, detail=None) -> None:
    """Fire-and-forget event insert; safe to call from request handlers."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _insert_event(kind, video_id, status, client_ip=client_ip, user_agent=user_agent,
                      bytes_sent=bytes_sent, detail=detail)
        return
    # A dangling task is fine: _insert_event swallows its own failures.
    asyncio.create_task(asyncio.to_thread(
        _insert_event, kind, video_id, status, client_ip=client_ip,
        user_agent=user_agent, bytes_sent=bytes_sent, detail=detail,
    ))


def client_from_request(request) -> tuple:
    """Return (client_ip, user_agent) for a request, preferring X-Forwarded-For."""
    try:
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        ip = forwarded or (request.client.host if request.client else None)
        user_agent = (request.headers.get("user-agent") or "").strip()[:250] or None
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


def record_stream_usage(request, response, *, kind, video_id, status=None, detail=None) -> None:
    """Record one response, counting the bytes a streaming body actually serves."""
    client_ip, user_agent = client_from_request(request)
    status = response.status_code if status is None else int(status)
    body = getattr(response, "body_iterator", None)
    if body is None:
        body_bytes = getattr(response, "body", None)
        record_usage_event(kind, video_id, status, client_ip=client_ip,
                           user_agent=user_agent,
                           bytes_sent=len(body_bytes) if isinstance(body_bytes, (bytes, bytearray)) else 0,
                           detail=detail)
        return

    async def _counting(iterator):
        served = 0
        try:
            async for chunk in iterator:
                served += _chunk_length(chunk)
                yield chunk
        finally:
            record_usage_event(kind, video_id, status, client_ip=client_ip,
                               user_agent=user_agent, bytes_sent=served, detail=detail)

    response.body_iterator = _counting(body)


def _client_breakdown(conn, window: str) -> list:
    """Per client: totals plus a per-kind split and the last seen timestamp."""
    rows = conn.execute(
        "SELECT COALESCE(client_ip, 'unknown') AS client_ip, kind, COUNT(*) AS requests, "
        "COALESCE(SUM(bytes_sent), 0) AS bytes, MAX(ts)::text AS last_seen, "
        "(array_agg(user_agent ORDER BY ts DESC) FILTER (WHERE user_agent IS NOT NULL AND user_agent <> ''))[1] AS user_agent "
        "FROM resolver_usage_events WHERE ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1, 2",
        (window,),
    ).fetchall()
    clients = {}
    for client_ip, kind, requests, bytes_sent, last_seen, user_agent in rows:
        entry = clients.setdefault(client_ip, {
            "client_ip": client_ip, "requests": 0, "bytes": 0,
            "last_seen": None, "user_agent": None, "kinds": {},
        })
        entry["requests"] += int(requests)
        entry["bytes"] += int(bytes_sent)
        if last_seen and (entry["last_seen"] is None or last_seen > entry["last_seen"]):
            entry["last_seen"] = last_seen
            if user_agent:
                entry["user_agent"] = user_agent
        entry["kinds"][kind] = {"requests": int(requests), "bytes": int(bytes_sent)}
    ordered = sorted(clients.values(), key=lambda item: (-item["bytes"], -item["requests"]))
    return ordered[:15]


def usage_summary(conn, *, days: int = 14) -> dict:
    """Aggregate the retained events by day, hour, kind, client, and video."""
    window = str(max(1, min(int(days), USAGE_EVENT_RETENTION_DAYS)))
    by_day = conn.execute(
        "SELECT to_char(date_trunc('day', ts), 'YYYY-MM-DD') AS day, kind, "
        "COUNT(*) AS requests, COALESCE(SUM(bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events WHERE ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1, 2 ORDER BY 1, 2",
        (window,),
    ).fetchall()
    by_kind = conn.execute(
        "SELECT kind, COUNT(*) AS requests, COALESCE(SUM(bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events WHERE ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1 ORDER BY bytes DESC",
        (window,),
    ).fetchall()
    by_hour = conn.execute(
        "SELECT to_char(date_trunc('hour', ts), 'YYYY-MM-DD\"T\"HH24') AS hour, kind, "
        "COUNT(*) AS requests, COALESCE(SUM(bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events WHERE ts >= NOW() - interval '48 hours' "
        "GROUP BY 1, 2 ORDER BY 1, 2",
    ).fetchall()
    hour_of_day = conn.execute(
        "SELECT EXTRACT(hour FROM ts)::int AS hour, kind, COUNT(*) AS requests, "
        "COALESCE(SUM(bytes_sent), 0) AS bytes "
        "FROM resolver_usage_events WHERE ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1, 2 ORDER BY 1, 2",
        (window,),
    ).fetchall()
    by_video = conn.execute(
        "SELECT e.video_id, COALESCE(v.title, '') AS title, COUNT(*) AS requests, "
        "COALESCE(SUM(e.bytes_sent), 0) AS bytes, MAX(e.ts)::text AS last_seen "
        "FROM resolver_usage_events e LEFT JOIN videos v ON v.id = e.video_id "
        "WHERE e.kind = %s AND e.ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1, 2 ORDER BY bytes DESC, requests DESC LIMIT 10",
        (KIND_PLAYBACK, window),
    ).fetchall()
    errors = conn.execute(
        "SELECT status, COUNT(*) AS requests FROM resolver_usage_events "
        "WHERE status >= 300 AND ts >= NOW() - (%s || ' days')::interval "
        "GROUP BY 1 ORDER BY requests DESC",
        (window,),
    ).fetchall()
    return {
        "days": int(window),
        "by_day": [
            {"day": row[0], "kind": row[1], "requests": int(row[2]), "bytes": int(row[3])}
            for row in by_day
        ],
        "by_kind": [
            {"kind": row[0], "requests": int(row[1]), "bytes": int(row[2])}
            for row in by_kind
        ],
        "by_client": _client_breakdown(conn, window),
        "by_hour": [
            {"hour": row[0], "kind": row[1], "requests": int(row[2]), "bytes": int(row[3])}
            for row in by_hour
        ],
        "hour_of_day": [
            {"hour": int(row[0]), "kind": row[1], "requests": int(row[2]), "bytes": int(row[3])}
            for row in hour_of_day
        ],
        "by_video": [
            {"video_id": row[0], "title": row[1], "requests": int(row[2]),
             "bytes": int(row[3]), "last_seen": row[4]}
            for row in by_video
        ],
        "errors": [
            {"status": int(row[0]), "requests": int(row[1])}
            for row in errors
        ],
    }
