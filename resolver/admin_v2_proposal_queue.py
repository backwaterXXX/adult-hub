"""The shared proposal queue over HTTP (Stage 6.2).

The panel still reviews cast claims through ``/api/v2/proposals``, which reads
``video_cast_proposals``. This module serves the queue those claims now also land
in - ``video_proposals`` - so a name or a metadata change can be reviewed without
waiting for the old table to be retired.

Reading is open to the panel; deciding is a write and goes through the same
authorization as every other admin mutation. A decision records the reviewer and
the time and appends an event, and nothing here writes cast: approving a claim is
still a decision, not an edit.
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


DECISION_STATUSES = ("approved", "rejected", "skipped", "withdrawn")


def _route_decision(router, admin):
    @router.post("/api/v2/proposal-queue/{proposal_id}/decision")
    async def decide(proposal_id: str, request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        # The body is read after authorization, like every other mutation: a
        # malformed payload must not be answered before the origin check.
        from resolver.admin_v2_proposals import _json_body

        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        status = str(payload.get("status") or "").strip().lower()
        if status != "pending" and status not in DECISION_STATUSES:
            return admin.JSONResponse(
                {"ok": False,
                 "error": "Status must be approved, rejected, skipped, withdrawn or pending."},
                status_code=400)
        actor = str(payload.get("actor") or "reviewer").strip()[:120] or "reviewer"
        note = payload.get("note")
        try:
            from common import db
            from common.proposals import decide_proposal, revert_proposal

            def apply():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    if status == "pending":
                        previous = revert_proposal(conn, proposal_id, actor=actor, note=note)
                        outcome = previous is not None
                    else:
                        outcome = decide_proposal(conn, proposal_id, status=status,
                                                  actor=actor, note=note)
                        previous = status if outcome else None
                    conn.commit()
                finally:
                    conn.close()
                return outcome, previous

            changed, previous = await admin.asyncio.to_thread(apply)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal queue decision", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The decision was not stored."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, "changed": bool(changed), "status": status,
                                   "previous": previous})


def _route_apply(router, admin):
    @router.post("/api/v2/proposal-queue/{proposal_id}/apply")
    async def apply_decision(proposal_id: str, request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        from resolver.admin_v2_proposals import _json_body

        payload = await _json_body(request) or {}
        actor = str(payload.get("actor") or "reviewer").strip()[:120] or "reviewer"
        dry_run = bool(payload.get("dry_run"))
        try:
            from common import db
            from common.proposals import NotApplicable, apply_proposal

            def write():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    outcome = apply_proposal(conn, proposal_id, actor=actor, dry_run=dry_run)
                    conn.commit()
                finally:
                    conn.close()
                return outcome

            outcome = await admin.asyncio.to_thread(write)
        except NotApplicable as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal queue apply", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The proposal was not applied."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, **outcome})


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
    _route_decision(router, admin)
    _route_apply(router, admin)
    return router
