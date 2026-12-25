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


def _group_decision_payload(payload) -> tuple[str, str, str] | None:
    """The three fields a group decision carries: kind, claim and target status."""
    kind = str(payload.get("kind") or "").strip().lower()
    claim = payload.get("claim")
    status = str(payload.get("status") or "").strip().lower()
    if kind not in _known_kinds() or not isinstance(claim, str):
        return None
    if status != "pending" and status not in DECISION_STATUSES:
        return None
    return kind, claim, status


def _route_groups(router, admin):
    """The queue collapsed to one row per repeated claim.

    At this scale the queue is not reviewable row by row: 8 420 waiting names are
    2 239 claims and one of them covers two thousand films. Grouping is a decision
    aid, not an automation - every film in the group still gets its own event.
    """

    @router.get("/api/v2/proposal-queue/groups")
    async def groups(request: Request, kind: str = Query("performer_name", max_length=40),
                     status: str = Query("pending", max_length=20),
                     source: str | None = Query(None, max_length=80),
                     limit: int = Query(100, ge=1, le=500)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import db
            from common.proposals import list_proposal_groups

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    rows = list_proposal_groups(conn, kind=kind, status=status,
                                                source=source, limit=limit)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, "groups": rows, "kind": kind.strip().lower(),
                        "status": status.strip().lower(), "limit": limit}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal queue groups", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Proposal groups are unavailable."},
                                      status_code=503)


def _route_group_decision(router, admin):
    """Decide the whole claim, one event per film."""

    @router.post("/api/v2/proposal-queue/groups/decision")
    async def decide_group(request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        # The body is read after authorization: a malformed payload is not answered
        # before the origin check, like every other mutation.
        from resolver.admin_v2_proposals import _json_body

        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        fields = _group_decision_payload(payload)
        if fields is None:
            return admin.JSONResponse(
                {"ok": False,
                 "error": "A known kind, a claim and a status of approved, rejected, skipped"
                          " or pending are required."},
                status_code=400)
        kind, claim, status = fields
        actor = str(payload.get("actor") or "reviewer").strip()[:120] or "reviewer"
        note = payload.get("note")
        try:
            from common import db
            from common.proposals import decide_proposal_group

            def apply():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    outcome = decide_proposal_group(conn, kind=kind, claim=claim, status=status,
                                                    actor=actor, note=note)
                    conn.commit()
                finally:
                    conn.close()
                return outcome

            outcome = await admin.asyncio.to_thread(apply)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in proposal group decision", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The decision was not stored."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, **outcome})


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
                    source: str | None = Query(None, max_length=80),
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
                                          video_id=video_id, source=source,
                                          offset=offset, limit=limit)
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


QUEUE_TARGET_SQL = """
    SELECT p.video_id, p.performer_id,
           COALESCE(p.payload->>'decision_job_id', p.evidence->>'job_id')
    FROM video_proposals p WHERE p.proposal_id = %s
"""


def _route_queue_evidence(router, admin):
    """The two pictures a cast claim is reviewed against, read from the queue.

    A reviewer compares the performer's own photos with the face the matcher
    compared, so the panel asks for one claim's evidence at a time instead of
    shipping images with the list.
    """

    @router.get("/api/v2/proposal-queue/{proposal_id}/evidence")
    async def proposal_evidence(proposal_id: str, request: Request):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            import base64

            from common import db
            from common.video_face_evidence import load_evidence, load_moment_ledger
            from resolver.admin_v2_proposals import (POSTER_SQL, _reference_urls)

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    row = conn.execute(QUEUE_TARGET_SQL, (str(proposal_id),)).fetchone()
                    if row is None:
                        return None
                    video_id, performer_id, job_id = row[0], row[1], row[2]
                    reference_urls, reference_source = _reference_urls(conn, performer_id)
                    evidence = load_evidence(conn, job_id) if job_id else None
                    ledger = load_moment_ledger(conn, job_id or "")
                    poster = None
                    if evidence is None:
                        # A claim made before the crop was kept still needs a picture
                        # of the film: the poster frame costs no transfer.
                        poster_row = conn.execute(POSTER_SQL, (video_id,)).fetchone()
                        poster = (None if poster_row is None or not poster_row[0]
                                  else bytes(poster_row[0]))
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
                elif poster is not None:
                    frame = {
                        "source": "poster",
                        "image_data_url": "data:image/jpeg;base64,"
                                          + base64.b64encode(poster).decode("ascii"),
                    }
                return {
                    "ok": True,
                    "video_id": video_id,
                    "performer_id": performer_id,
                    "has_face_crop": evidence is not None,
                    "frame": frame,
                    "reference_urls": reference_urls,
                    "reference_url": reference_urls[0] if reference_urls else None,
                    "reference_source": reference_source,
                    # the moments this run certified, not just the one picture (see
                    # raport-face-moments-2512)
                    "evidence_status": ledger["status"],
                    "evidence_run": ledger["run_number"],
                    "independent_moments": ledger["independent_moment_count"],
                    "moments": [{"moment_ordinal": item["moment_ordinal"],
                                 "timestamp_seconds": item["timestamp_seconds"],
                                 "has_crop": item["crop_available"]}
                                for item in ledger["moments"]],
                }

            payload = await admin.asyncio.to_thread(build)
            if payload is None:
                return admin.JSONResponse({"ok": False, "error": "Unknown proposal."},
                                          status_code=404)
            return admin.JSONResponse(payload)
        except Exception:
            logger.warning("Request failed in proposal queue evidence", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Evidence is unavailable."},
                                      status_code=503)


def _known_kinds() -> tuple[str, ...]:
    from common.proposals import KINDS

    return tuple(entry["kind"] for entry in KINDS)


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_overview(router, admin)
    _route_queue(router, admin)
    # The group routes are registered before the per-proposal ones: "/groups/decision"
    # would otherwise be read as a proposal whose id is "groups".
    _route_groups(router, admin)
    _route_group_decision(router, admin)
    _route_queue_evidence(router, admin)
    _route_decision(router, admin)
    _route_apply(router, admin)
    return router
