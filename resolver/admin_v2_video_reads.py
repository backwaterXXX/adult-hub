"""Small, read-only Admin v2 reads for one film.

Two things a film detail needs and the aggregate screens cannot give cheaply:

* the copies that belong to *this* film (the duplicate screen is a paginated list
  of every merge in the library, which is the wrong shape for a detail panel), and
* whether each name in the cast is actually in the performer catalog, so an
  uncertain name can be shown as uncertain without loading the whole catalog into
  the browser.

Both are scoped to one video id, both are paginated, and neither writes anything.

They live under ``/api/v2/videos/…`` rather than under ``/api/v2/library/videos/…``
because that prefix is already owned by the greedy ``{video_id:path}`` detail route,
which would swallow every sub-path declared after it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request

logger = logging.getLogger(__name__)

MAX_LIMIT = 100


def register_video_read_routes(router: APIRouter, admin) -> None:
    _route_linked_copies(router, admin)
    _route_cast_names(router, admin)


def _forbidden(admin, request):
    if admin._admin_blocked(request):
        return admin.JSONResponse({"error": "Admin is only available locally."}, status_code=403)
    return None


def _clamp(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), MAX_LIMIT)), max(0, int(offset))


def _fetch_video(conn, video_id: str):
    return conn.execute(
        """SELECT v.id, v.title, v.provider, v.duration, v.playable,
                  (SELECT vs.channel_id FROM video_sources vs
                    WHERE vs.video_id = v.id AND vs.is_active = 1
                    ORDER BY vs.priority LIMIT 1) AS channel_id
             FROM videos v WHERE v.id = %s""",
        (video_id,),
    ).fetchone()


def _copies_for_video(conn, video_id: str) -> list[dict]:
    """Active exact-duplicate decisions that name this film, either as keeper or copy."""
    rows = conn.execute(
        """
        SELECT d.operation_id, d.keeper_id, d.loser_id, d.created_at,
               fk.fingerprint AS keeper_hash, fl.fingerprint AS loser_hash,
               k.title AS keeper_title, k.duration AS keeper_duration,
               (SELECT vs.channel_id FROM video_sources vs
                 WHERE vs.video_id = k.id AND vs.is_active = 1 ORDER BY vs.priority LIMIT 1)
                 AS keeper_channel,
               k.playable AS keeper_playable,
               l.title AS loser_title, l.duration AS loser_duration,
               (SELECT vs.channel_id FROM video_sources vs
                 WHERE vs.video_id = l.id AND vs.is_active = 1 ORDER BY vs.priority LIMIT 1)
                 AS loser_channel,
               l.playable AS loser_playable
        FROM video_duplicate_decisions d
        JOIN videos k ON k.id = d.keeper_id
        JOIN videos l ON l.id = d.loser_id
        LEFT JOIN video_fingerprints fk ON fk.video_id = d.keeper_id AND fk.algorithm = 'OSHASH'
        LEFT JOIN video_fingerprints fl ON fl.video_id = d.loser_id AND fl.algorithm = 'OSHASH'
        WHERE d.state = 'active' AND (d.keeper_id = %s OR d.loser_id = %s)
        ORDER BY d.created_at DESC, d.loser_id
        """,
        (video_id, video_id),
    ).fetchall()
    copies: list[dict] = []
    for row in rows:
        (operation_id, keeper_id, loser_id, created_at, keeper_hash, loser_hash,
         keeper_title, keeper_duration, keeper_channel, keeper_playable,
         loser_title, loser_duration, loser_channel, loser_playable) = row
        exact = bool(keeper_hash and keeper_hash == loser_hash)
        same_item = str(keeper_id) == str(loser_id)
        if not exact and str(operation_id) != "telegram_file_id":
            continue
        other_id = loser_id if str(keeper_id) == video_id else keeper_id
        is_keeper = str(keeper_id) == video_id
        copies.append({
            "id": str(other_id),
            "title": str(loser_title if other_id == loser_id else keeper_title or ""),
            "duration_seconds": int((loser_duration if other_id == loser_id else keeper_duration) or 0) or None,
            "channel_id": str(loser_channel if other_id == loser_id else keeper_channel or ""),
            "availability": _availability(loser_playable if other_id == loser_id else keeper_playable),
            "relationship": "kept" if is_keeper else "merged into this film",
            "match": "same file hash" if exact else "same telegram file id",
            "decided_at": _iso(created_at),
            "operation_id": str(operation_id),
            "self_reference": same_item,
        })
    return copies


def _iso(value) -> str | None:
    """Timestamps arrive as datetime or as an epoch number depending on the driver."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    return str(value)


def _availability(playable) -> str:
    if playable is None:
        return "unknown"
    return "available" if int(playable) else "unavailable"


def _cast_names(conn, video_id: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT vp.performer_name, c.id, c.name, c.active
        FROM video_performers vp
        LEFT JOIN performer_catalog c ON lower(c.name) = lower(vp.performer_name)
        WHERE vp.video_id = %s
        ORDER BY vp.position
        """,
        (video_id,),
    ).fetchall()
    names = []
    for row in rows:
        name, performer_id, canonical, active = row
        names.append({
            "name": str(name),
            "in_catalog": performer_id is not None,
            "performer_id": str(performer_id) if performer_id else None,
            "catalog_name": str(canonical) if canonical else None,
            "active": None if active is None else bool(active),
        })
    return names


def _aliases_for(conn, performer_ids: list[str]) -> dict[str, list[str]]:
    if not performer_ids:
        return {}
    rows = conn.execute(
        "SELECT performer_id, alias FROM performer_catalog_aliases "
        "WHERE performer_id = ANY(%s) ORDER BY alias",
        (performer_ids,),
    ).fetchall()
    aliases: dict[str, list[str]] = {}
    for performer_id, alias in rows:
        aliases.setdefault(str(performer_id), []).append(str(alias))
    return aliases


def _route_linked_copies(router, admin) -> None:
    @router.get("/api/v2/videos/{video_id}/copies")
    async def admin_v2_video_linked_copies(
        video_id: str,
        request: Request,
        limit: int = Query(25, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0, le=2_147_483_647),
    ):
        denied = _forbidden(admin, request)
        if denied:
            return denied
        limit, offset = _clamp(limit, offset)
        try:
            from common import db
            conn = db.connect(admin.HUB_DB_URL)
            try:
                video = _fetch_video(conn, video_id)
                if video is None:
                    return admin.JSONResponse({"error": "Unknown film."}, status_code=404)
                copies = _copies_for_video(conn, video_id)
            finally:
                conn.close()
        except Exception:
            logger.warning("Could not read linked copies for %s", video_id, exc_info=True)
            return admin.JSONResponse({"error": "Could not load the copies of this film."},
                                     status_code=503)
        page = copies[offset:offset + limit]
        return {
            "ok": True,
            "video_id": video_id,
            "copies": page,
            "total": len(copies),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(page) < len(copies),
        }


def _route_cast_names(router, admin) -> None:
    @router.get("/api/v2/videos/{video_id}/cast")
    async def admin_v2_video_cast(
        video_id: str,
        request: Request,
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0, le=2_147_483_647),
    ):
        denied = _forbidden(admin, request)
        if denied:
            return denied
        limit, offset = _clamp(limit, offset)
        try:
            from common import db
            conn = db.connect(admin.HUB_DB_URL)
            try:
                video = _fetch_video(conn, video_id)
                if video is None:
                    return admin.JSONResponse({"error": "Unknown film."}, status_code=404)
                names = _cast_names(conn, video_id)
                aliases = _aliases_for(
                    conn, [entry["performer_id"] for entry in names if entry["performer_id"]])
            finally:
                conn.close()
        except Exception:
            logger.warning("Could not read the cast of %s", video_id, exc_info=True)
            return admin.JSONResponse({"error": "Could not load the cast of this film."},
                                     status_code=503)
        for entry in names:
            if entry["performer_id"]:
                entry["aliases"] = aliases.get(entry["performer_id"], [])
        page = names[offset:offset + limit]
        return {
            "ok": True,
            "video_id": video_id,
            "names": page,
            "total": len(names),
            "unknown_total": sum(1 for entry in names if not entry["in_catalog"]),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(page) < len(names),
        }
