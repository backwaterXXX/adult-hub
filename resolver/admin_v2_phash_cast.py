"""Admin v2 routes for scheduled pHash face analysis and reversible auto-cast (A52)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from common import db
from common import face_cast_control
from common import face_cast_pilot
from common.face_cast_auto import (
    dry_run_recent_qualifications,
    normalize_source_key,
    revert_face_cast_batch,
    revert_face_cast_decision,
)
from common.phash_schedule_face import (
    VALID_AUTO_MODES,
    build_cross_service_status,
    load_face_cast_settings,
)
from resolver.admin_v2_errors import V2ErrorRoute

_VALID_SOURCES = {"all", "phash-generation", "queue"}
_VALID_MODES = set(VALID_AUTO_MODES)
_VALID_OUTCOMES = {
    "shadow_would_apply",
    "applied",
    "blocked",
    "already_in_cast",
    "reverted",
    "revert_conflict",
    "failed",
}


def _err(http_status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content={"error": code, "message": message, **extra},
    )


def _read_denied(admin, request: Request):
    """Refuse an unauthenticated read before any query runs.

    The four GETs here return performer names, identifiers, verification notes
    and decision history, so they take the same block as the rest of Admin v2
    instead of relying on a token being configured.
    """
    if admin._admin_blocked(request):
        return _err(403, "forbidden", "Admin is only available locally.")
    return None


def _resolve_hours(hours: int | None, since_days: int | None) -> int | None:
    if hours is not None:
        return max(1, min(8760, int(hours)))
    if since_days is not None:
        return max(1, min(365, int(since_days))) * 24
    return None


def _job_filters(source: str, hours: int | None, alias: str = "j") -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if source != "all":
        clauses.append(f"{alias}.source_kind = %s")
        params.append(source)
    if hours is not None:
        clauses.append(f"{alias}.created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)")
        params.append(int(hours))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


# A decision belongs to whichever task ran it: a pHash job, or a face-only analysis row
# whose id never appears in video_phash_jobs. Joining only the pHash table hid every
# face-only decision from the panel while the dry-run of the same rows counted them, so
# the pilot's screen was missing precisely the films the pilot had analysed. The lateral
# join hands both parents the same shape, and the existing channel/window filters keep
# working against it.
DECISION_PARENT_JOIN = """
        JOIN LATERAL (
            SELECT jp.source_kind, jp.created_at
              FROM video_phash_jobs jp WHERE jp.id = d.phash_job_id
            UNION ALL
            SELECT ja.source_kind, ja.created_at
              FROM video_face_analysis_jobs ja WHERE ja.job_id = d.analysis_job_id
        ) j ON TRUE
        """


def _query_phash_and_queue_stats(conn: Any, source: str, hours: int | None) -> dict[str, Any]:
    j_where, j_params = _job_filters(source, hours, alias="j")
    prow = conn.execute(
        f"""
        SELECT count(DISTINCT j.video_id),
               count(DISTINCT j.video_id) FILTER (WHERE j.state = 'done'),
               count(*) FILTER (WHERE j.state = 'done' AND j.job_kind = 'phash'),
               count(*) FILTER (WHERE j.state = 'failed' AND j.job_kind = 'phash')
        FROM video_phash_jobs j
        {j_where}
        """,
        tuple(j_params),
    ).fetchone()

    f_where, f_params = _job_filters(source, hours, alias="f")
    frow = conn.execute(
        f"""
        SELECT count(DISTINCT f.video_id),
               count(DISTINCT f.video_id) FILTER (WHERE f.state = 'queued'),
               count(DISTINCT f.video_id) FILTER (WHERE f.state = 'processing'),
               count(DISTINCT f.video_id) FILTER (WHERE f.state = 'done'),
               count(DISTINCT f.video_id) FILTER (WHERE f.state = 'skipped'),
               count(DISTINCT f.video_id) FILTER (WHERE f.state = 'failed'),
               count(DISTINCT f.video_id) FILTER (WHERE f.reason = 'no_frames_extracted'),
               count(DISTINCT f.video_id) FILTER (WHERE f.reason = 'disabled_while_queued'),
               count(*) FILTER (WHERE f.state = 'queued'),
               count(*) FILTER (WHERE f.state = 'done'),
               count(*) FILTER (WHERE f.state = 'skipped'),
               count(*) FILTER (WHERE f.state = 'failed')
        FROM video_face_analysis_jobs f
        {f_where}
        """,
        tuple(f_params),
    ).fetchone()

    d_where, d_params = _job_filters(source, hours, alias="j")
    drow = conn.execute(
        f"""
        SELECT count(DISTINCT d.video_id) FILTER (WHERE d.reason = 'no_usable_face'),
               count(DISTINCT d.video_id) FILTER (
                   WHERE d.level = 'candidate'
                      OR d.reason ~* '(^|[^a-z])ambiguous'
                      OR d.reason ILIKE '%%lookalike%%'
               ),
               count(DISTINCT d.video_id) FILTER (WHERE d.level = 'auto'),
               count(*) FILTER (WHERE d.level = 'auto'),
               count(*) FILTER (WHERE d.level = 'candidate'),
               count(*) FILTER (WHERE d.level = 'no_result')
        FROM video_face_decisions d{DECISION_PARENT_JOIN}
        {d_where}
        """,
        tuple(d_params),
    ).fetchone()

    return {
        "films_selected": int(prow[0] or 0),
        "films_phash_stored": int(prow[1] or 0),
        "phash_jobs_done": int(prow[2] or 0),
        "phash_jobs_failed": int(prow[3] or 0),
        "films_face_queued": int(frow[1] or 0),
        "films_face_processing": int(frow[2] or 0),
        "films_face_done": int(frow[3] or 0),
        "films_face_skipped": int(frow[4] or 0),
        "films_face_failed": int(frow[5] or 0),
        "films_no_frames": int(frow[6] or 0),
        "films_stopped_flag_off": int(frow[7] or 0),
        "queue_jobs_queued": int(frow[8] or 0),
        "queue_jobs_done": int(frow[9] or 0),
        "queue_jobs_skipped": int(frow[10] or 0),
        "queue_jobs_failed": int(frow[11] or 0),
        "films_no_usable_face": int(drow[0] or 0),
        "films_ambiguous": int(drow[1] or 0),
        "films_suggestions": int(drow[2] or 0),
        "shadow_auto_suggestions": int(drow[3] or 0),
        "shadow_candidate_suggestions": int(drow[4] or 0),
        "shadow_no_result": int(drow[5] or 0),
    }


def _query_auto_cast_stats(conn: Any, source: str, hours: int | None) -> dict[str, Any]:
    a_where, a_params = _job_filters(source, hours, alias="a")
    row = conn.execute(
        f"""
        SELECT count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'shadow_would_apply'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'applied'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'applied' AND a.cast_action = 'cast_first'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'applied' AND a.cast_action = 'cast_widened'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'reverted'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'revert_conflict'),
               count(DISTINCT a.video_id) FILTER (WHERE a.outcome = 'blocked'),
               count(*) FILTER (WHERE a.outcome = 'shadow_would_apply'),
               count(*) FILTER (WHERE a.outcome = 'applied'),
               count(*) FILTER (WHERE a.outcome = 'applied' AND a.cast_action = 'cast_first'),
               count(*) FILTER (WHERE a.outcome = 'applied' AND a.cast_action = 'cast_widened'),
               count(*) FILTER (WHERE a.outcome = 'reverted'),
               count(*) FILTER (WHERE a.outcome = 'revert_conflict'),
               count(*) FILTER (WHERE a.outcome = 'blocked'),
               count(*) FILTER (WHERE a.outcome = 'already_in_cast'),
               count(*) FILTER (WHERE a.outcome = 'failed')
        FROM face_cast_decisions_audit a
        {a_where}
        """,
        tuple(a_params),
    ).fetchone()

    reason_where = a_where + (" AND " if a_where else "WHERE ") + "a.outcome = 'blocked'"
    reason_rows = conn.execute(
        f"SELECT a.reason, count(*) FROM face_cast_decisions_audit a {reason_where} "
        "GROUP BY a.reason ORDER BY count(*) DESC, a.reason ASC",
        tuple(a_params),
    ).fetchall()

    # A SHADOW run writes no audit row - nothing there would name a person - so its
    # answer lives on the anonymous decision row. These are the numbers a pilot
    # reads: how many films would have been cast, and why the rest were held back.
    s_where, s_params = _job_filters(source, hours, alias="j")
    shadow_row = conn.execute(
        f"""
        SELECT count(DISTINCT d.video_id) FILTER (WHERE d.auto_gate = 'would_apply'),
               count(*) FILTER (WHERE d.auto_gate = 'would_apply'),
               count(DISTINCT d.video_id) FILTER (WHERE d.auto_gate = 'blocked'),
               count(DISTINCT d.video_id) FILTER (WHERE d.auto_gate = 'already_in_cast')
        FROM video_face_decisions d{DECISION_PARENT_JOIN}
        {s_where}
        """,
        tuple(s_params),
    ).fetchone()
    shadow_reason_rows = conn.execute(
        f"""
        SELECT d.auto_gate_reason, count(DISTINCT d.video_id), count(*)
        FROM video_face_decisions d{DECISION_PARENT_JOIN}
        {s_where}
        {"AND" if s_where else "WHERE"} d.auto_gate IS NOT NULL
        GROUP BY d.auto_gate_reason
        ORDER BY count(*) DESC, d.auto_gate_reason ASC
        """,
        tuple(s_params),
    ).fetchall()

    shadow = {
        "would_apply_films": int(shadow_row[0] or 0),
        "would_apply_decisions": int(shadow_row[1] or 0),
        "blocked_films": int(shadow_row[2] or 0),
        "already_in_cast_films": int(shadow_row[3] or 0),
        "reasons": {
            str(r[0] or "unknown"): {"films": int(r[1] or 0), "decisions": int(r[2] or 0)}
            for r in shadow_reason_rows
        },
    }

    return {
        "films": {
            # The audit holds OFF/AUTO history only; the SHADOW answer is counted on
            # the anonymous decision row, so a pilot is visible without a record of
            # who the matcher saw.
            "shadow_would_apply": shadow["would_apply_films"],
            "applied": int(row[1] or 0),
            "cast_first": int(row[2] or 0),
            "cast_widened": int(row[3] or 0),
            "reverted": int(row[4] or 0),
            "revert_conflicts": int(row[5] or 0),
            "blocked": int(row[6] or 0),
        },
        "decisions": {
            "shadow_would_apply": shadow["would_apply_decisions"],
            "applied": int(row[8] or 0),
            "cast_first": int(row[9] or 0),
            "cast_widened": int(row[10] or 0),
            "reverted": int(row[11] or 0),
            "revert_conflicts": int(row[12] or 0),
            "blocked": int(row[13] or 0),
            "already_in_cast": int(row[14] or 0),
            "failed": int(row[15] or 0),
        },
        "block_reasons": {str(r[0]): int(r[1]) for r in reason_rows},
        "shadow": shadow,
    }


def _json_obj(raw: Any) -> Any:
    return json.loads(raw) if isinstance(raw, (str, bytes)) else raw


def _recent_setting_events(conn: Any, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT event_id, actor, before_settings, after_settings, reason, created_at "
        "FROM face_cast_setting_events ORDER BY event_id DESC LIMIT %s",
        (int(limit),),
    ).fetchall()
    return [
        {
            "event_id": int(r[0]),
            "actor": str(r[1]),
            "before": _json_obj(r[2]) or {},
            "after": _json_obj(r[3]) or {},
            "reason": r[4],
            "created_at": str(r[5]),
        }
        for r in rows
    ]


def _update_settings(
    conn: Any,
    *,
    schedule_analysis_enabled: bool,
    auto_apply_enabled: bool,
    auto_mode: str,
    actor: str,
    reason: str | None,
) -> dict[str, Any]:
    """Write the change through the shared module, so the CLI and the panel agree."""
    return face_cast_control.apply_settings(
        conn,
        schedule_analysis_enabled=schedule_analysis_enabled,
        auto_apply_enabled=auto_apply_enabled,
        auto_mode=auto_mode,
        actor=actor,
        reason=reason,
    )


def _handle_overview(admin, source: str, hours: int | None, since_days: int | None):
    src = str(source or "all").strip().lower()
    if src not in _VALID_SOURCES:
        return _err(400, "invalid_request", f"Unsupported source {source!r}")
    window_hours = _resolve_hours(hours, since_days)
    conn = db.connect(admin.HUB_DB_URL)
    try:
        pipeline = _query_phash_and_queue_stats(conn, src, window_hours)
        cast_stats = _query_auto_cast_stats(conn, src, window_hours)
        elig_perf = conn.execute(
            "SELECT count(*) FROM face_cast_eligible_performers "
            "WHERE opt_in_enabled = TRUE AND adult_verified = TRUE AND revoked_at IS NULL"
        ).fetchone()[0]
        elig_src = conn.execute(
            "SELECT count(*) FROM face_cast_eligible_sources "
            "WHERE opt_in_enabled = TRUE AND adult_verified = TRUE AND revoked_at IS NULL"
        ).fetchone()[0]
        return {
            "filters": {"source": src, "hours": window_hours},
            "settings": load_face_cast_settings(conn),
            "services": build_cross_service_status(conn),
            "pipeline": pipeline,
            "films": {
                "selected": pipeline["films_selected"],
                "phash_stored": pipeline["films_phash_stored"],
                "face_queued": pipeline["films_face_queued"],
                "face_processing": pipeline["films_face_processing"],
                "face_done": pipeline["films_face_done"],
                "face_skipped": pipeline["films_face_skipped"],
                "face_failed": pipeline["films_face_failed"],
                "no_frames": pipeline["films_no_frames"],
                "no_usable_face": pipeline["films_no_usable_face"],
                "ambiguous": pipeline["films_ambiguous"],
                "suggestions": pipeline["films_suggestions"],
                "stopped_flag_off": pipeline["films_stopped_flag_off"],
                **cast_stats["films"],
            },
            "decisions": {
                "shadow_auto_suggestions": pipeline["shadow_auto_suggestions"],
                "shadow_candidate_suggestions": pipeline["shadow_candidate_suggestions"],
                "shadow_no_result": pipeline["shadow_no_result"],
                **cast_stats["decisions"],
            },
            "block_reasons": cast_stats["block_reasons"],
            # Aggregate SHADOW answers only: a code per film and its reason, with no
            # candidate, name or cast list anywhere in the payload.
            "shadow": cast_stats["shadow"],
            "eligibility": {"performers": int(elig_perf or 0), "sources": int(elig_src or 0)},
            # Pilot state, quota and the identity-free rejection counters (0056).
            "pilot": face_cast_pilot.pilot_assessment(conn),
            "recent_setting_events": _recent_setting_events(conn, limit=10),
        }
    finally:
        conn.close()


def _handle_get_settings(admin):
    conn = db.connect(admin.HUB_DB_URL)
    try:
        return {
            "settings": load_face_cast_settings(conn),
            "services": build_cross_service_status(conn),
            "events": _recent_setting_events(conn, limit=25),
        }
    finally:
        conn.close()


async def _handle_set_settings(admin, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    body = await admin._json_body(request)
    allowed = {"schedule_analysis_enabled", "auto_apply_enabled", "auto_mode", "reason"}
    if not isinstance(body, dict) or not set(body).issubset(allowed) or not body:
        return _err(400, "invalid_request", "Provide settings fields to update.")

    conn = db.connect(admin.HUB_DB_URL)
    try:
        cur = load_face_cast_settings(conn)
        sched = body.get("schedule_analysis_enabled", cur["schedule_analysis_wanted"])
        auto_apply = body.get("auto_apply_enabled", cur["auto_apply_wanted"])
        mode = body.get("auto_mode", cur["auto_mode_wanted"])
        if not isinstance(sched, bool) or not isinstance(auto_apply, bool):
            return _err(400, "invalid_request", "Boolean flags must be true or false.")
        mode_norm = str(mode).strip().lower() if isinstance(mode, str) else ""
        if mode_norm not in _VALID_MODES:
            return _err(400, "invalid_request", "auto_mode must be off, shadow, or auto.")
        if mode_norm == "auto" and not auto_apply:
            return _err(
                400,
                "invalid_request",
                "Enabling auto_mode='auto' requires explicit auto_apply_enabled=true.",
            )
        updated = _update_settings(
            conn,
            schedule_analysis_enabled=sched,
            auto_apply_enabled=auto_apply,
            auto_mode=mode_norm,
            actor=admin._actor(request),
            reason=body.get("reason"),
        )
        conn.commit()
        return {"settings": updated, "events": _recent_setting_events(conn, limit=10)}
    finally:
        conn.close()


async def _handle_emergency_stop(admin, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    body = await admin._json_body(request)
    if body is None:
        body = {}
    if not isinstance(body, dict) or not set(body).issubset({"reason"}):
        return _err(400, "invalid_request", "Only optional reason is allowed.")
    conn = db.connect(admin.HUB_DB_URL)
    try:
        result = face_cast_control.stop(
            conn,
            actor=admin._actor(request),
            reason=str(body.get("reason") or "emergency_stop"),
        )
        conn.commit()
        # "Verified" is the effective state, not merely a written row: the same
        # check the operator command line reports, so neither can claim a stop
        # that did not take effect.
        return {
            "stopped": bool(result["stopped"]),
            "verified": bool(result["verified"]),
            "problems": result["problems"],
            "settings": result["settings"],
            "jobs": result["jobs"],
        }
    finally:
        conn.close()


def _handle_get_eligibility(admin, limit: int):
    clamped = max(1, min(500, int(limit)))
    conn = db.connect(admin.HUB_DB_URL)
    try:
        perf_rows = conn.execute(
            """
            SELECT e.performer_id, c.name, c.active, e.opt_in_enabled, e.adult_verified,
                   e.verified_by, e.verified_at, e.revoked_at, e.verification_note
            FROM face_cast_eligible_performers e
            JOIN performer_catalog c ON c.id = e.performer_id
            ORDER BY e.updated_at DESC
            LIMIT %s
            """,
            (clamped,),
        ).fetchall()
        src_rows = conn.execute(
            """
            SELECT source_key, source_kind, source_value, opt_in_enabled, adult_verified,
                   allow_without_existing_cast, verified_by, verified_at, revoked_at, verification_note
            FROM face_cast_eligible_sources
            ORDER BY updated_at DESC
            LIMIT %s
            """,
            (clamped,),
        ).fetchall()
        return {
            "performers": [
                {
                    "performer_id": str(r[0]),
                    "name": str(r[1]),
                    "active": bool(r[2]),
                    "opt_in_enabled": bool(r[3]),
                    "adult_verified": bool(r[4]),
                    "verified_by": r[5],
                    "verified_at": str(r[6]) if r[6] else None,
                    "revoked_at": str(r[7]) if r[7] else None,
                    "verification_note": r[8],
                }
                for r in perf_rows
            ],
            "sources": [
                {
                    "source_key": str(r[0]),
                    "source_kind": str(r[1]),
                    "source_value": str(r[2]),
                    "opt_in_enabled": bool(r[3]),
                    "adult_verified": bool(r[4]),
                    "allow_without_existing_cast": bool(r[5]),
                    "verified_by": r[6],
                    "verified_at": str(r[7]) if r[7] else None,
                    "revoked_at": str(r[8]) if r[8] else None,
                    "verification_note": r[9],
                }
                for r in src_rows
            ],
        }
    finally:
        conn.close()


async def _handle_set_performer_eligibility(admin, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    body = await admin._json_body(request)
    allowed = {"performer_id", "opt_in_enabled", "adult_verified", "verification_note"}
    if not isinstance(body, dict) or not set(body).issubset(allowed):
        return _err(400, "invalid_request", "Unexpected fields in performer eligibility request.")
    pid = str(body.get("performer_id") or "").strip()
    opt_in = body.get("opt_in_enabled")
    verified = body.get("adult_verified")
    if not pid or not isinstance(opt_in, bool) or not isinstance(verified, bool):
        return _err(400, "invalid_request", "performer_id, opt_in_enabled, and adult_verified are required.")
    if opt_in and not verified:
        return _err(400, "invalid_request", "adult_verified must be true before opt-in can be enabled.")

    actor = admin._actor(request)
    note = str(body.get("verification_note") or "")[:300] or None
    conn = db.connect(admin.HUB_DB_URL)
    try:
        if conn.execute("SELECT 1 FROM performer_catalog WHERE id = %s", (pid,)).fetchone() is None:
            return _err(404, "not_found", "Unknown performer_id.")
        conn.execute(
            """
            INSERT INTO face_cast_eligible_performers
                (performer_id, opt_in_enabled, adult_verified, verification_note,
                 verified_by, verified_at, revoked_at, revoked_by, updated_at, updated_by)
            VALUES (%s, %s, %s, %s,
                    CASE WHEN %s THEN %s ELSE NULL END,
                    CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                    CASE WHEN NOT %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                    CASE WHEN NOT %s THEN %s ELSE NULL END,
                    CURRENT_TIMESTAMP, %s)
            ON CONFLICT (performer_id) DO UPDATE SET
                opt_in_enabled = EXCLUDED.opt_in_enabled,
                adult_verified = EXCLUDED.adult_verified,
                verification_note = COALESCE(EXCLUDED.verification_note, face_cast_eligible_performers.verification_note),
                verified_by = COALESCE(EXCLUDED.verified_by, face_cast_eligible_performers.verified_by),
                verified_at = COALESCE(EXCLUDED.verified_at, face_cast_eligible_performers.verified_at),
                revoked_at = EXCLUDED.revoked_at,
                revoked_by = EXCLUDED.revoked_by,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = EXCLUDED.updated_by
            """,
            (pid, opt_in, verified, note, verified, actor, verified, opt_in, opt_in, actor, actor),
        )
        conn.commit()
        return {"performer_id": pid, "opt_in_enabled": opt_in, "adult_verified": verified}
    finally:
        conn.close()


async def _handle_set_source_eligibility(admin, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    body = await admin._json_body(request)
    allowed = {
        "source_kind", "source_value", "opt_in_enabled",
        "adult_verified", "allow_without_existing_cast", "verification_note",
    }
    if not isinstance(body, dict) or not set(body).issubset(allowed):
        return _err(400, "invalid_request", "Unexpected fields in source eligibility request.")
    opt_in = body.get("opt_in_enabled")
    verified = body.get("adult_verified")
    allow_empty = body.get("allow_without_existing_cast", True)
    if not isinstance(opt_in, bool) or not isinstance(verified, bool) or not isinstance(allow_empty, bool):
        return _err(400, "invalid_request", "Boolean eligibility flags are required.")
    if opt_in and not verified:
        return _err(400, "invalid_request", "adult_verified must be true before opt-in can be enabled.")
    try:
        key = normalize_source_key(str(body.get("source_kind") or ""), str(body.get("source_value") or ""))
    except ValueError as exc:
        return _err(400, "invalid_request", str(exc))

    kind = str(body["source_kind"]).strip().lower()
    val = str(body["source_value"]).strip()
    actor = admin._actor(request)
    note = str(body.get("verification_note") or "")[:300] or None
    conn = db.connect(admin.HUB_DB_URL)
    try:
        conn.execute(
            """
            INSERT INTO face_cast_eligible_sources
                (source_key, source_kind, source_value, opt_in_enabled, adult_verified,
                 allow_without_existing_cast, verification_note, verified_by, verified_at,
                 revoked_at, revoked_by, updated_at, updated_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s THEN %s ELSE NULL END,
                    CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                    CASE WHEN NOT %s THEN CURRENT_TIMESTAMP ELSE NULL END,
                    CASE WHEN NOT %s THEN %s ELSE NULL END,
                    CURRENT_TIMESTAMP, %s)
            ON CONFLICT (source_key) DO UPDATE SET
                opt_in_enabled = EXCLUDED.opt_in_enabled,
                adult_verified = EXCLUDED.adult_verified,
                allow_without_existing_cast = EXCLUDED.allow_without_existing_cast,
                verification_note = COALESCE(EXCLUDED.verification_note, face_cast_eligible_sources.verification_note),
                verified_by = COALESCE(EXCLUDED.verified_by, face_cast_eligible_sources.verified_by),
                verified_at = COALESCE(EXCLUDED.verified_at, face_cast_eligible_sources.verified_at),
                revoked_at = EXCLUDED.revoked_at,
                revoked_by = EXCLUDED.revoked_by,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = EXCLUDED.updated_by
            """,
            (key, kind, val, opt_in, verified, allow_empty, note,
             verified, actor, verified, opt_in, opt_in, actor, actor),
        )
        conn.commit()
        return {"source_key": key, "opt_in_enabled": opt_in, "adult_verified": verified}
    finally:
        conn.close()


def _decision_clauses(
    src: str, mode: str | None, outcome: str | None, video_id: str | None, batch_id: str | None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for col, val, active in (
        ("source_kind", src, src != "all"),
        ("mode", mode, mode is not None),
        ("outcome", outcome, outcome is not None),
        ("video_id", video_id, bool(video_id)),
        ("batch_id", batch_id, bool(batch_id)),
    ):
        if active:
            clauses.append(f"{col} = %s")
            params.append(val)
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def _handle_list_decisions(
    admin, source: str, mode: str | None, outcome: str | None,
    video_id: str | None, batch_id: str | None, limit: int,
    hours: int | None = None, since_days: int | None = None,
):
    src = str(source or "all").strip().lower()
    if src not in _VALID_SOURCES:
        return _err(400, "invalid_request", f"Unsupported source {source!r}")
    if mode is not None and mode not in _VALID_MODES:
        return _err(400, "invalid_request", f"Unsupported mode {mode!r}")
    if outcome is not None and outcome not in _VALID_OUTCOMES:
        return _err(400, "invalid_request", f"Unsupported outcome {outcome!r}")
    clamped = max(1, min(200, int(limit)))
    window_hours = _resolve_hours(hours, since_days)
    where, params = _decision_clauses(src, mode, outcome, video_id, batch_id)
    if window_hours is not None:
        where = (where + " AND " if where else "WHERE ") + (
            "created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)")
        params.append(int(window_hours))

    conn = db.connect(admin.HUB_DB_URL)
    try:
        rows = conn.execute(
            f"""
            SELECT decision_id, batch_id, job_id, video_id, performer_id, performer_name,
                   source_kind, run_id, mode, outcome, reason, cast_before, cast_after,
                   added_names, cast_action, confirming_source, decided_by,
                   created_at, reverted_at, reverted_by, revert_note
            FROM face_cast_decisions_audit
            {where}
            ORDER BY decision_id DESC
            LIMIT %s
            """,
            (*params, clamped),
        ).fetchall()
        return {
            "limit": clamped,
            "filters": {"source": src, "hours": window_hours},
            "decisions": [
                {
                    "decision_id": int(r[0]),
                    "batch_id": str(r[1]),
                    "job_id": str(r[2]),
                    "video_id": str(r[3]),
                    "performer_id": str(r[4]),
                    "performer_name": str(r[5]),
                    "source_kind": str(r[6]),
                    "run_id": r[7],
                    "mode": str(r[8]),
                    "outcome": str(r[9]),
                    "reason": str(r[10]),
                    "cast_before": _json_obj(r[11]) or [],
                    "cast_after": _json_obj(r[12]),
                    "added_names": _json_obj(r[13]) or [],
                    "cast_action": r[14],
                    "confirming_source": r[15],
                    "decided_by": str(r[16]),
                    "created_at": str(r[17]),
                    "reverted_at": str(r[18]) if r[18] else None,
                    "reverted_by": r[19],
                    "revert_note": r[20],
                }
                for r in rows
            ],
        }
    finally:
        conn.close()


async def _parse_revert_body(admin, request: Request) -> tuple[bool, str, JSONResponse | None]:
    body = await admin._json_body(request)
    if body is None:
        body = {}
    if not isinstance(body, dict) or not set(body).issubset({"dry_run", "reason"}):
        return True, "", _err(400, "invalid_request", "Only dry_run and reason are supported.")
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        return True, "", _err(400, "invalid_request", "dry_run must be a boolean.")
    return dry_run, str(body.get("reason") or ""), None


async def _handle_revert_one(admin, decision_id: int, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    dry_run, reason, err = await _parse_revert_body(admin, request)
    if err is not None:
        return err
    conn = db.connect(admin.HUB_DB_URL)
    try:
        report = revert_face_cast_decision(
            conn, int(decision_id), actor=admin._actor(request), reason=reason, dry_run=dry_run,
        )
        conn.rollback() if dry_run else conn.commit()
        if report["status"] == "not_found":
            return _err(404, "not_found", "Unknown face-cast decision.")
        if report["status"] == "conflict":
            return _err(409, report.get("reason") or "conflict", "Cast changed since auto-apply.", **report)
        if report["status"] in {"not_applied", "already_reverted", "video_missing"}:
            return _err(409, report["status"], "Decision cannot be reverted in current state.", **report)
        return report
    finally:
        conn.close()


async def _handle_revert_batch(admin, batch_id: str, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    dry_run, reason, err = await _parse_revert_body(admin, request)
    if err is not None:
        return err
    conn = db.connect(admin.HUB_DB_URL)
    try:
        report = revert_face_cast_batch(
            conn, batch_id, actor=admin._actor(request), reason=reason, dry_run=dry_run,
        )
        conn.rollback() if dry_run else conn.commit()
        if report["total"] == 0:
            return _err(404, "not_found", "No applied decisions found for batch.")
        if report["conflicts"] > 0 and report["reverted"] == 0 and not dry_run:
            return _err(409, "conflict", "All decisions in batch conflicted on revert.", **report)
        return report
    finally:
        conn.close()


def _handle_get_pilot(admin):
    conn = db.connect(admin.HUB_DB_URL)
    try:
        return face_cast_pilot.pilot_assessment(conn)
    finally:
        conn.close()


async def _handle_set_pilot(admin, request: Request):
    denied = admin._write_denied(request)
    if denied:
        return denied
    body = await admin._json_body(request)
    allowed = {"pilot_enabled", "pilot_max_applies", "reset_applied_count", "reason"}
    if not isinstance(body, dict) or not set(body).issubset(allowed) or not body:
        return _err(400, "invalid_request", "Provide pilot fields to update.")
    enabled = body.get("pilot_enabled")
    if not isinstance(enabled, bool):
        return _err(400, "invalid_request", "pilot_enabled must be a boolean.")
    max_applies = body.get("pilot_max_applies")
    if max_applies is not None and (isinstance(max_applies, bool) or not isinstance(max_applies, int)):
        return _err(400, "invalid_request", "pilot_max_applies must be an integer or null.")
    reset = body.get("reset_applied_count", False)
    if not isinstance(reset, bool):
        return _err(400, "invalid_request", "reset_applied_count must be a boolean.")

    conn = db.connect(admin.HUB_DB_URL)
    try:
        try:
            state = face_cast_pilot.apply_pilot_settings(
                conn,
                pilot_enabled=enabled,
                pilot_max_applies=max_applies,
                reset_applied_count=reset,
                actor=admin._actor(request),
                reason=body.get("reason"),
            )
        except ValueError as exc:
            conn.rollback()
            return _err(400, "invalid_request", str(exc))
        conn.commit()
        response = {
            "pilot": state,
            "assessment": face_cast_pilot.pilot_assessment(conn),
            "events": _recent_setting_events(conn, limit=10),
        }
        if not enabled:
            # Operators reaching for "pilot off" as an emergency stop must be
            # told it only removes the cap; writes stop via auto_mode=off/stop.
            response["note"] = (
                "pilot_enabled=false removes the hard cap but does not stop "
                "auto writes; auto_mode and auto_apply_enabled are untouched. "
                "Use auto_mode=off or POST /api/v2/phash-cast/stop to halt them."
            )
        return response
    finally:
        conn.close()


def _handle_dry_run(admin, limit: int, hours: int | None, source: str):
    conn = db.connect(admin.HUB_DB_URL)
    try:
        try:
            return dry_run_recent_qualifications(
                conn, limit=limit, hours=hours, source=source,
            )
        except ValueError as exc:
            return _err(400, "invalid_request", str(exc))
    finally:
        conn.close()


def _register_control_routes(router: APIRouter, admin) -> None:
    @router.get("/api/v2/phash-cast/overview")
    def overview(
        request: Request,
        source: str = "all",
        hours: int | None = None,
        since_days: int | None = None,
    ):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_overview(admin, source, hours, since_days)

    @router.get("/api/v2/phash-cast/settings")
    def get_settings(request: Request):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_get_settings(admin)

    @router.post("/api/v2/phash-cast/settings")
    async def set_settings(request: Request):
        return await _handle_set_settings(admin, request)

    @router.post("/api/v2/phash-cast/stop")
    async def emergency_stop(request: Request):
        return await _handle_emergency_stop(admin, request)

    @router.get("/api/v2/phash-cast/eligibility")
    def get_eligibility(request: Request, limit: int = 100):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_get_eligibility(admin, limit)

    _register_pilot_routes(router, admin)


def _register_pilot_routes(router: APIRouter, admin) -> None:
    """The 0056 pilot surface: state, capped enable/disable, read-only dry-run."""

    @router.get("/api/v2/phash-cast/pilot")
    def get_pilot(request: Request):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_get_pilot(admin)

    @router.post("/api/v2/phash-cast/pilot")
    async def set_pilot(request: Request):
        return await _handle_set_pilot(admin, request)

    @router.get("/api/v2/phash-cast/dry-run")
    def pilot_dry_run(
        request: Request,
        limit: int = 100,
        hours: int | None = None,
        source: str = "all",
    ):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_dry_run(admin, limit, hours, source)


def _register_decision_routes(router: APIRouter, admin) -> None:
    @router.post("/api/v2/phash-cast/eligibility/performers")
    async def set_performer_eligibility(request: Request):
        return await _handle_set_performer_eligibility(admin, request)

    @router.post("/api/v2/phash-cast/eligibility/sources")
    async def set_source_eligibility(request: Request):
        return await _handle_set_source_eligibility(admin, request)

    @router.get("/api/v2/phash-cast/decisions")
    def list_decisions(
        request: Request,
        source: str = "all",
        mode: str | None = None,
        outcome: str | None = None,
        video_id: str | None = None,
        batch_id: str | None = None,
        limit: int = 50,
        hours: int | None = None,
        since_days: int | None = None,
    ):
        denied = _read_denied(admin, request)
        if denied:
            return denied
        return _handle_list_decisions(
            admin, source, mode, outcome, video_id, batch_id, limit, hours, since_days)

    @router.post("/api/v2/phash-cast/decisions/{decision_id}/revert")
    async def revert_one(decision_id: int, request: Request):
        return await _handle_revert_one(admin, decision_id, request)

    @router.post("/api/v2/phash-cast/batches/{batch_id}/revert")
    async def revert_batch(batch_id: str, request: Request):
        return await _handle_revert_batch(admin, batch_id, request)


def build_router(admin) -> APIRouter:
    """Register Admin v2 routes for scheduled pHash face analysis and auto-cast."""
    router = APIRouter(route_class=V2ErrorRoute)
    _register_control_routes(router, admin)
    _register_decision_routes(router, admin)
    return router
