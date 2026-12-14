"""Cast proposal queue and review panel API for Admin v2.

Every source that believes a performer belongs to a film writes one row through
``common.video_cast_proposals``; this module exposes the queue the reviewer works
through and the numbers the panel shows before any historical batch runs.
"""

import logging

from fastapi import APIRouter, Body, Query, Request

from resolver.admin_v2_errors import V2ErrorRoute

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


def _route_decision(router, admin):
    @router.post("/api/v2/proposals/{proposal_id}/decision")
    async def decide(proposal_id: str, request: Request,
                     payload: dict = Body(...)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("approved", "rejected", "pending"):
            return admin.JSONResponse(
                {"ok": False, "error": "Status must be approved, rejected or pending."},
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


def _route_apply(router, admin):
    @router.post("/api/v2/proposals/apply")
    async def apply_to_cast(request: Request, payload: dict = Body(...)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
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
    return router
