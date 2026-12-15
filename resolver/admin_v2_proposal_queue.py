"""Read-only API for the shared proposal queue (Stage 6.2).

The panel still reviews cast claims through ``/api/v2/proposals``, which reads
``video_cast_proposals``. This module serves the queue those claims now also land
in - ``video_proposals`` - so the next screen can show every kind in one place
without waiting for the old table to be retired.

Read-only on purpose: a decision endpoint needs the reviewer's UI beside it, or it
is an invitation to change a queue nobody can see.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request

from resolver.admin_v2_errors import V2ErrorRoute

logger = logging.getLogger(__name__)

MAX_LIMIT = 500


def _route_overview(router, admin):
    @router.get("/api/v2/proposal-queue/overview")
    async def overview(request: Request, hours: int = Query(168, ge=1, le=8760)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.proposals import proposal_stats

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    stats = proposal_stats(conn, hours=hours)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, **stats, "kinds": sorted(_known_kinds())}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except Exception:
            logger.warning("Request failed in proposal queue overview", exc_info=True)
            return admin.JSONResponse(
                {"ok": False, "error": "Proposal queue overview is unavailable."},
                status_code=503)


def _route_queue(router, admin):
    @router.get("/api/v2/proposal-queue")
    async def queue(request: Request, kind: str | None = Query(None, max_length=40),
                    status: str | None = Query(None, max_length=20),
                    video_id: str | None = Query(None, max_length=200),
                    offset: int = Query(0, ge=0, le=2_147_483_647),
                    limit: int = Query(50, ge=1, le=MAX_LIMIT)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.proposals import list_proposals

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    rows = list_proposals(conn, kind=kind, status=status,
                                          video_id=video_id, offset=offset, limit=limit)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, "proposals": rows, "offset": offset, "limit": limit}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal queue", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Proposal queue is unavailable."},
                                      status_code=503)


def _known_kinds() -> tuple[str, ...]:
    from common.proposals import KINDS

    return tuple(entry["kind"] for entry in KINDS)


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_overview(router, admin)
    _route_queue(router, admin)
    return router
