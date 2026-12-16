"""The automation side of Admin V2: what it did, what needs a person, one switch.

Three ideas keep this view small enough to read every day:

* a decision is not the same thing as a change, and the panel shows both numbers
  instead of one: ``applied`` means data moved, ``closed`` means the claim was
  already true;
* the default view is exceptions only. A deferred claim is not work: it waits for
  the source, and the panel counts it in a line called "waiting", not in a list
  somebody has to clear;
* a rule can be switched off and a decision can be taken back, both from here.

Nothing in this module decides anything: ``common/automation.py`` owns the rules,
the history and the undo, and these routes are the thin read/write skin over it.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request

from resolver.admin_v2_errors import V2ErrorRoute

logger = logging.getLogger(__name__)

MAX_LIMIT = 500


def _automation_overview(admin, hours: int) -> dict:
    from common import automation, db, processing_state

    conn = db.connect(admin.HUB_DB_URL)
    try:
        automation.ensure_rules(conn)
        stats = automation.automation_stats(conn, hours=hours)
        digest = automation.attention_digest(conn, hours=min(hours, 24 * 7))
        stages = processing_state.stage_stats(conn)
        stored = automation.load_rules(conn)
        try:
            from common.performer_lookalikes import audit_freshness

            freshness = audit_freshness(conn)
        except Exception:
            freshness = {"audit_is_stale": True, "reason": "unavailable"}
        conn.rollback()
    finally:
        conn.close()
    rules = [{**entry, "enabled": stored.get(entry["rule_id"], {}).get("enabled", True)}
             for entry in automation.rule_catalog()]
    enabled = sum(1 for entry in rules if entry["enabled"])
    return {
        "ok": True,
        "stats": stats,
        "attention": digest,
        "stages": stages,
        "rules": {"total": len(rules), "enabled": enabled},
        "gallery_audit": freshness,
        "transfer": _budget(),
        "worker": _worker(admin),
    }


def _budget() -> dict:
    try:
        from common.telegram_transfer_budget import budget_usage

        return budget_usage()
    except Exception:
        logger.debug("Ignored exception in budget usage", exc_info=True)
        return {"available": False, "reason": "unavailable"}


def _worker(admin) -> dict:
    try:
        capabilities = admin._capabilities()
    except Exception:
        return {"available": False}
    worker = dict(capabilities.get("worker") or {})
    # The panel needs to know whether a worker is there, not its action list.
    worker.pop("actions", None)
    worker["ready"] = bool(capabilities.get("worker_ready"))
    worker["missing_actions"] = len(capabilities.get("worker", {}).get("missing_actions") or [])
    return worker


def _route_overview(router, admin):
    @router.get("/api/v2/automation/overview")
    async def overview(request: Request, hours: int = Query(168, ge=1, le=8760)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            return admin.JSONResponse(
                await admin.asyncio.to_thread(_automation_overview, admin, hours))
        except Exception:
            logger.warning("Request failed in automation overview", exc_info=True)
            return admin.JSONResponse(
                {"ok": False, "error": "The automation overview is unavailable."},
                status_code=503)


def _route_attention(router, admin):
    @router.get("/api/v2/automation/attention")
    async def attention(request: Request, hours: int = Query(168, ge=1, le=8760),
                        limit: int = Query(20, ge=1, le=100)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import automation, db

            def build():
                from common import automation_attention

                conn = db.connect(admin.HUB_DB_URL)
                try:
                    digest = automation.attention_digest(conn, hours=hours, limit=limit)
                    # The same rows read as two different questions: "is anything
                    # stuck" and "is there a suggestion I could read". The older keys
                    # stay, so a client that only knows ``items`` keeps working.
                    classified = automation_attention.report(conn, hours=hours, limit=limit)
                    conn.rollback()
                finally:
                    conn.close()
                return {"ok": True, **digest, **classified, "transfer": _budget(),
                        "worker": _worker(admin)}

            return admin.JSONResponse(await admin.asyncio.to_thread(build))
        except Exception:
            logger.warning("Request failed in automation attention", exc_info=True)
            return admin.JSONResponse(
                {"ok": False, "error": "The attention digest is unavailable."},
                status_code=503)


def _route_rules(router, admin):
    @router.get("/api/v2/automation/rules")
    async def rules(request: Request, hours: int = Query(168, ge=1, le=8760)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import automation, db

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    automation.ensure_rules(conn)
                    stored = automation.load_rules(conn)
                    stats = automation.automation_stats(conn, hours=hours)
                    conn.commit()
                finally:
                    conn.close()
                counts: dict[str, dict] = {}
                for entry in stats["by_rule"]:
                    counts.setdefault(entry["rule_id"], entry)
                return [{**entry,
                         "enabled": stored.get(entry["rule_id"], {}).get("enabled", True),
                         "decisions": counts.get(entry["rule_id"], {}).get("decisions", 0),
                         "changes": counts.get(entry["rule_id"], {}).get("changes", 0)}
                        for entry in automation.rule_catalog()]

            entries = await admin.asyncio.to_thread(build)
            return admin.JSONResponse({"ok": True, "rules": entries, "since_hours": hours})
        except Exception:
            logger.warning("Request failed in automation rules", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The rule list is unavailable."},
                                      status_code=503)


def _route_rule_switch(router, admin):
    @router.post("/api/v2/automation/rules/{rule_id}/enabled")
    async def switch(rule_id: str, request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        from resolver.admin_v2_proposals import _json_body

        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        if set(payload) - {"enabled", "actor"} or "enabled" not in payload:
            return admin.JSONResponse(
                {"ok": False, "error": "Only 'enabled' and 'actor' are accepted."},
                status_code=400)
        if not isinstance(payload.get("enabled"), bool):
            return admin.JSONResponse(
                {"ok": False, "error": "'enabled' must be true or false."}, status_code=400)
        try:
            from common import automation, db

            def write():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    automation.ensure_rules(conn)
                    outcome = automation.set_rule_enabled(conn, rule_id, payload["enabled"])
                    conn.commit()
                finally:
                    conn.close()
                return outcome

            outcome = await admin.asyncio.to_thread(write)
        except Exception:
            logger.warning("Request failed in automation rule switch", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The rule was not changed."},
                                      status_code=503)
        if not outcome.get("found"):
            return admin.JSONResponse({"ok": False, "error": "Unknown rule."}, status_code=404)
        return admin.JSONResponse({"ok": True, **outcome})


def _route_decisions(router, admin):
    @router.get("/api/v2/automation/decisions")
    async def decisions(request: Request, decision: str | None = None,
                        rule: str | None = None, outcome: str | None = None,
                        video_id: str | None = None, changed: bool = False,
                        conflicts: bool = False, offset: int = Query(0, ge=0),
                        limit: int = Query(50, ge=1, le=MAX_LIMIT)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."},
                                      status_code=403)
        try:
            from common import automation, db

            def build():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    records = automation.list_decisions(
                        conn, decision=decision, rule_id=rule, outcome=outcome,
                        video_id=video_id, changed_only=changed, conflicts_only=conflicts,
                        offset=offset, limit=limit)
                    conn.rollback()
                finally:
                    conn.close()
                return records

            records = await admin.asyncio.to_thread(build)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in automation decisions", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The history is unavailable."},
                                      status_code=503)
        return admin.JSONResponse({"ok": True, "decisions": records, "offset": offset,
                                   "limit": limit})


def _revert_options(payload: dict) -> tuple[tuple[bool, bool, str] | None, str | None]:
    """The three fields a revert carries, plus what is wrong with them if anything."""
    if set(payload) - {"dry_run", "force", "actor"}:
        return None, "Only 'dry_run', 'force' and 'actor' are accepted."
    dry_run = payload.get("dry_run", True)
    force = payload.get("force", False)
    if not isinstance(dry_run, bool) or not isinstance(force, bool):
        return None, "'dry_run' and 'force' must be true or false."
    actor = str(payload.get("actor") or "reviewer").strip()[:120] or "reviewer"
    return (dry_run, force, actor), None


def _route_revert(router, admin):
    @router.post("/api/v2/automation/decisions/{decision_id}/revert")
    async def revert(decision_id: str, request: Request):
        # The id is parsed after authorization, like the body: a malformed request
        # is answered by the same gate as a well-formed one.
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            numeric_id = int(str(decision_id).strip())
        except (TypeError, ValueError):
            return admin.JSONResponse(
                {"ok": False, "error": "A numeric decision id is required."}, status_code=400)
        from resolver.admin_v2_proposals import _json_body

        payload = await _json_body(request)
        if payload is None:
            return admin.JSONResponse({"ok": False, "error": "A JSON body is required."},
                                      status_code=400)
        options, problem = _revert_options(payload)
        if problem is not None:
            return admin.JSONResponse({"ok": False, "error": problem}, status_code=400)
        dry_run, force, actor = options
        try:
            from common import automation, db

            def write():
                conn = db.connect(admin.HUB_DB_URL)
                try:
                    outcome = automation.revert_decision(
                        conn, numeric_id, dry_run=dry_run, actor=actor, force=force)
                    if dry_run:
                        conn.rollback()
                    else:
                        conn.commit()
                finally:
                    conn.close()
                return outcome

            outcome = await admin.asyncio.to_thread(write)
        except Exception:
            logger.warning("Request failed in automation revert", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "The revert was not stored."},
                                      status_code=503)
        if not outcome.get("ok"):
            reason = str(outcome.get("reason") or "")
            status_code = 404 if reason in ("unknown_decision",) else 409
            return admin.JSONResponse({"ok": False, "error": reason, **outcome},
                                      status_code=status_code)
        return admin.JSONResponse({**outcome})


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_overview(router, admin)
    _route_attention(router, admin)
    _route_rules(router, admin)
    # The literal rules route is declared before the parameterised one, so
    # ``/rules`` is never read as a rule id.
    _route_rule_switch(router, admin)
    _route_decisions(router, admin)
    _route_revert(router, admin)
    return router
