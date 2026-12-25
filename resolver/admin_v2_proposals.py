"""Cast proposal queue and review panel API for Admin v2.

Every source that believes a performer belongs to a film writes one row through
``common.video_cast_proposals``; this module exposes the queue the reviewer works
through and the numbers the panel shows before any historical batch runs.
"""

import base64
import logging

from fastapi import APIRouter, Query, Request

from resolver.admin_v2_errors import V2ErrorRoute
from resolver.admin_v2_source_bodies import MAX_REQUEST_BYTES

logger = logging.getLogger(__name__)

OVERVIEW_SQL = """
    SELECT
      (SELECT count(*) FROM video_face_decisions
        WHERE created_at >= now() - make_interval(hours => %s)) AS analyses,
      (SELECT count(*) FROM video_phash_jobs
        WHERE state = 'failed' AND finished_at >= now() - make_interval(hours => %s)) AS errors,
      (SELECT count(*) FROM video_phash_jobs
        WHERE state = 'done' AND finished_at >= now() - make_interval(hours => %s)) AS analysed_jobs
"""


def _route_overview(router, admin):
    @router.get("/api/v2/proposals/overview")
    async def overview(request: Request, hours: int = Query(168, ge=1, le=8760)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.video_cast_proposals import proposal_stats

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    row = conn.execute(OVERVIEW_SQL, (hours, hours, hours)).fetchone()
                    conn.rollback()
                    stats = proposal_stats(conn, since_hours=hours)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, "analyses": int(row[0]), "errors": int(row[1]),
                        "analysed_jobs": int(row[2]), **stats}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except Exception:
            logger.warning("Request failed in proposal overview", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Proposal overview is unavailable."},
                                      status_code=503)


def _route_queue(router, admin):
    @router.get("/api/v2/proposals")
    async def queue(request: Request, video_id: str | None = Query(None),
                    status: str | None = Query(None), source: str | None = Query(None),
                    limit: int = Query(50, ge=1, le=500)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.video_cast_proposals import list_proposals

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    rows = list_proposals(conn, video_id=video_id, status=status,
                                          source=source, limit=limit)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, "proposals": rows}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal queue", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Proposal queue is unavailable."},
                                      status_code=503)


async def _json_body(request: Request):
    """The request's JSON object, read only after the caller authorized it.

    A declared ``Body(...)`` makes FastAPI parse (and reject) the payload before the
    handler runs, which would answer a malformed body before the origin check every
    other admin mutation makes first. Reading it here keeps that order, and the size
    limit is the one the rest of the panel applies.
    """
    length = request.headers.get("content-length")
    try:
        if length is not None and int(length) > MAX_REQUEST_BYTES:
            return None
        payload = await request.json()
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _route_decision(router, admin):
    @router.post("/api/v2/proposals/{proposal_id}/decision")
    async def decide(proposal_id: str, request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("approved", "rejected", "skipped", "pending"):
            return admin.JSONResponse(
                {"ok": False, "error": "Status must be approved, rejected, skipped or pending."},
                status_code=400)
        actor = str(payload.get("actor") or "reviewer").strip()[:120]
        note = payload.get("note")
        try:
            from common import db
            from common.video_cast_proposals import decide_proposal, revert_proposal

            def apply():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    if status == "pending":
                        changed = revert_proposal(conn, proposal_id, actor=actor, note=note)
                    else:
                        changed = decide_proposal(conn, proposal_id, status=status,
                                                  actor=actor, note=note)
                    conn.commit()
                finally:
                    conn.close()
                return changed

            changed = await admin.asyncio.to_thread(apply)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal decision", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The decision was not stored."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, "changed": bool(changed), "status": status})


# The reviewer compares two pictures: the performer's reference photo and the face
# the matcher actually compared. Both are read on demand for one proposal, so a
# queue of a hundred rows does not ship a hundred images with the list.
# One reference photo is rarely enough to recognise somebody, so the screen gets a
# small scrollable set: recent active reference images, newest first.
REFERENCE_SQL = """
    SELECT DISTINCT source_url FROM performer_reference_images
    WHERE performer_id = %s AND active
    ORDER BY source_url
    LIMIT 8
"""
REFERENCE_LIMIT = 8
CATALOG_IMAGE_SQL = "SELECT image_url FROM performer_catalog WHERE id = %s"
POSTER_SQL = "SELECT image_bytes FROM video_phash_thumbnails WHERE video_id = %s"
PROPOSAL_TARGET_SQL = """
    SELECT video_id, performer_id, decision_job_id
    FROM video_cast_proposals WHERE proposal_id = %s
"""


def _reference_urls(conn, performer_id: str | None) -> tuple[list[str], str | None]:
    """The performer's own photos: reference images first, catalogue artwork after."""
    if not performer_id:
        return [], None
    rows = conn.execute(REFERENCE_SQL, (str(performer_id),)).fetchall()
    urls = [str(row[0]).strip() for row in rows if str(row[0] or "").strip()]
    if urls:
        return urls, "reference_image"
    row = conn.execute(CATALOG_IMAGE_SQL, (str(performer_id),)).fetchone()
    if row and str(row[0] or "").strip():
        return [str(row[0]).strip()], "catalog_image"
    return [], None


def _route_evidence(router, admin):
    @router.get("/api/v2/proposals/{proposal_id}/evidence")
    async def proposal_evidence(proposal_id: str, request: Request):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.video_face_evidence import load_evidence, load_moment_ledger

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    row = conn.execute(PROPOSAL_TARGET_SQL, (str(proposal_id),)).fetchone()
                    if row is None:
                        return None
                    video_id, performer_id, job_id = row[0], row[1], row[2]
                    reference_urls, reference_source = _reference_urls(conn, performer_id)
                    evidence = load_evidence(conn, job_id) if job_id else None
                    ledger = load_moment_ledger(conn, job_id or "")
                    poster = None
                    if evidence is None:
                        # A proposal made before the crop was kept still needs a
                        # picture of the film: the poster frame is already stored
                        # for every fingerprinted film and costs no transfer.
                        poster_row = conn.execute(POSTER_SQL, (video_id,)).fetchone()
                        poster = None if poster_row is None or not poster_row[0] \
                            else bytes(poster_row[0])
                    conn.rollback()
                finally:
                    conn.close()
                frame = None
                if evidence is not None:
                    frame = {
                        "source": "match",
                        "job_id": evidence["job_id"],
                        "timestamp_seconds": evidence["timestamp_seconds"],
                        "box_min_side": evidence["box_min_side"],
                        "detector_score": evidence["detector_score"],
                        "image_data_url": "data:image/jpeg;base64,"
                                          + base64.b64encode(evidence["image_bytes"]).decode("ascii"),
                    }
                elif poster:
                    frame = {
                        "source": "poster",
                        "job_id": None,
                        "timestamp_seconds": None,
                        "box_min_side": None,
                        "detector_score": None,
                        "image_data_url": "data:image/jpeg;base64,"
                                          + base64.b64encode(poster).decode("ascii"),
                    }
                return {"video_id": video_id,
                        "reference_url": reference_urls[0] if reference_urls else None,
                        "reference_urls": reference_urls[:REFERENCE_LIMIT],
                        "reference_source": reference_source, "frame": frame,
                        "has_reference": bool(reference_urls), "has_frame": frame is not None,
                        # raport-face-moments-2512: the reviewer is shown one picture, but
                        # the claim being validated is about separated moments of the film.
                        # The ledger says which attempt produced it, how many moments it
                        # certified, and whether that is a measured zero or no data at all.
                        "evidence_status": ledger["status"],
                        "evidence_run": ledger["run_number"],
                        "independent_moments": ledger["independent_moment_count"],
                        "moments": [{"moment_ordinal": item["moment_ordinal"],
                                     "timestamp_seconds": item["timestamp_seconds"],
                                     "has_crop": item["crop_available"]}
                                    for item in ledger["moments"]]}

            payload = await admin.asyncio.to_thread(build)
        except Exception:
            logger.warning("Request failed in proposal evidence", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Evidence is unavailable."},
                                      status_code=503)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "No such proposal."}, status_code=404)
        return admin.JSONResponse({"ok": True, **payload})


def _route_apply(router, admin):
    @router.post("/api/v2/proposals/apply")
    async def apply_to_cast(request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        video_id = str(payload.get("video_id") or "").strip()
        if not video_id:
            return admin.JSONResponse({"ok": False, "error": "A video id is required."},
                                      status_code=400)
        dry_run = bool(payload.get("dry_run", False))
        actor = str(payload.get("actor") or "reviewer").strip()[:120]
        try:
            from common import db
            from common.video_cast_proposals import UnknownVideo, apply_approved_cast

            def write():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    report = apply_approved_cast(conn, video_id, actor=actor, dry_run=dry_run)
                    if dry_run:
                        conn.rollback()
                    else:
                        conn.commit()
                finally:
                    conn.close()
                return report

            report = await admin.asyncio.to_thread(write)
        except UnknownVideo as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in cast application", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The cast was not written."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, **report})


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_overview(router, admin)
    _route_queue(router, admin)
    _route_decision(router, admin)
    _route_apply(router, admin)
    _route_evidence(router, admin)
    return router
