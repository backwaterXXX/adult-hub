"""Default-deny opt-in, multi-gate verification, and reversible auto-cast writer (A50-A51)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

from common import face_cast_pilot as pilot
from common.cast_merge import SCENE_CAST_EVIDENCE_KEY, cast_names, flatten_name
from common.performer_identity_conflicts import (
    CONFLICT_KINDS,
    KIND_ALIAS_SELF_NAME_MIRROR,
    bound_alias_scope_enabled,
    evaluate_identity_conflicts,
    identity_link_evidence_enabled,
)
from common.performer_lookalikes import audit_freshness
from common import face_only_analysis as face_only
from common.phash_schedule_face import load_face_cast_settings

AUTO_CAST_ACTOR = "automation:face_cast_v1"
RULE_VERSION = "face-cast-v1"
TRUSTED_CONFIRMATION_SOURCES = frozenset({
    "stashdb", "theporndb", "fansdb", "scene_match", "catalog", "metadata",
})
MIN_SUPPORT_FRAMES = 2
MIN_TEMPORAL_GAP_SECONDS = 1.0
MAX_DRY_RUN_HOURS = 8760  # one year; matches the admin cohort-window resolver
_DRY_RUN_SOURCES = frozenset({"phash-generation", "queue"})

# Gate refusals for an unattributed or misbound evidence read (raport-revrc2-r4-2712 B1):
# the reason a run is unattributed is not the reason a film held no moments, and an
# operator reading the audit needs the two apart. Both stop the write.
#
# The codes deliberately avoid the word "token": ``tools``/admin overviews are scanned for
# any token-shaped string so no attribution value or secret can reach a panel payload
# (``test_admin_v2_phash_cast.test_overview_separates_sources_windows_and_never_leaks_biometrics``),
# and a refusal must therefore name the condition rather than the field it is missing.
REASON_RUN_TOKEN_MISSING = "evidence_run_unattributed"
REASON_EVIDENCE_FILM_MISMATCH = "evidence_film_mismatch"

# The cohort read resolves a decision's fingerprint task the way
# ``_phash_job_for_decision`` does: the job the row names, or - for a face-only
# decision, which never owns a fingerprint job - the film's own finished one. Without
# it a ``source=`` filter silently dropped every face-only decision from the report.
PHASH_JOB_OF_DECISION = """
    LEFT JOIN video_face_analysis_jobs a ON a.job_id = d.analysis_job_id
    LEFT JOIN LATERAL (
        SELECT j.source_kind FROM video_phash_jobs j
        WHERE j.id = d.job_id
           OR (a.source_kind = %s AND j.video_id = d.video_id
               AND j.job_kind = ANY(%s) AND j.state = 'done')
        ORDER BY (j.id = d.job_id) DESC, j.finished_at DESC NULLS LAST, j.created_at DESC
        LIMIT 1
    ) j ON TRUE
"""
MIN_GALLERY_REFERENCES = 3

# Independent-metadata evidence v2 (raport-face-auto-gate-2412 §8.3): the live
# gate read resolution keys no writer produced and compared scene_match_source
# literally, so no real row could ever confirm. The corrected reads are kept
# behind a default-off switch so enabling the fix stays an operator decision.
INDEPENDENT_METADATA_EVIDENCE_FLAG = "FACE_CAST_INDEPENDENT_METADATA_EVIDENCE"
# Resolution-name keys the real writers emit (telegram parser, caption alias,
# scene apply, plus the historical ``performers``/``names`` the gate already read).
_RESOLUTION_NAME_KEYS = ("performers", "names", "performer_names", "raw_names",
                         SCENE_CAST_EVIDENCE_KEY)
_RESOLUTION_SCENE_ID_KEYS = ("external_id", "scene_external_id")
_PROVIDER_ID_PREFIXES = ("stashdb", "theporndb", "fansdb", "tpdb")
_EVIDENCE_V2_SCENE_DERIVED_MARKERS = ("performer_duration",)


def independent_metadata_evidence_enabled() -> bool:
    """Default-off: an unset flag never changes the live confirmation gate."""
    raw = os.getenv(INDEPENDENT_METADATA_EVIDENCE_FLAG)
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}

_PROMO_OR_COMPILATION_RE = re.compile(
    r"(?i)\b("
    r"trailer|teaser|preview|promo|behind the scenes|bts|making of|bloopers|"
    r"compilation|collection|anthology|best of|vol(?:ume)?\.?\s*\d+|"
    r"part\s*\d+\s*(?:of|/)\s*\d+|scene\s*\d+\s*(?:of|/)\s*\d+"
    r")\b"
)


def _json_val(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (str, bytes)):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default
    return raw


def normalize_source_key(source_kind: str, source_value: str) -> str:
    """Build canonical opt-in key for either a video material or a channel."""
    kind = str(source_kind or "").strip().lower()
    value = str(source_value or "").strip()
    if kind not in {"channel", "video"} or not value:
        raise ValueError("source_kind must be 'channel' or 'video' with non-empty source_value")
    if kind == "video":
        return f"video:{value}"
    return f"channel:{value.casefold()}"


def _candidate_channel_keys(video_id: str, channel_name: str | None) -> list[str]:
    keys: list[str] = []
    chan = str(channel_name or "").strip()
    if chan:
        keys.append(f"channel:{chan.casefold()}")
    if str(video_id).startswith("telegram:"):
        parts = str(video_id).split(":", 3)
        if len(parts) >= 2 and parts[1]:
            keys.append(f"channel:telegram:{parts[1]}")
    return keys


# Privilege order, not precedence: a job may fall back to a lower mode while it
# runs, never climb to a higher one.
_MODE_ORDER = {"off": 0, "shadow": 1, "auto": 2}


def job_write_mode(live_mode: str, job_mode: str | None) -> str:
    """The mode this job may write with, never wider than the one it started in.

    The panel can change the mode while a job runs, and a job that began in SHADOW
    must not apply a cast because the operator switched to AUTO a second later; that
    is a decision the next job takes, not this one. A SHADOW job keeps counting its
    own verdicts after the pilot is stopped, because a verdict names nobody.
    """
    if job_mode is None:
        return live_mode
    if job_mode not in _MODE_ORDER or live_mode not in _MODE_ORDER:
        from common.phash_schedule_face import UNKNOWN_MODE

        return UNKNOWN_MODE
    if live_mode == "off" and job_mode == "shadow":
        return "shadow"
    return live_mode if _MODE_ORDER[live_mode] <= _MODE_ORDER[job_mode] else job_mode


def _noop(mode: str, reason: str) -> dict[str, Any]:
    return {"action": "noop", "outcome": "noop", "mode": mode, "reason": reason,
            "changed": False}


def _settings_mode(settings: dict[str, Any], job_mode: str | None) -> str:
    """The mode this job may use, or ``unknown`` when the settings cannot be trusted."""
    from common.phash_schedule_face import UNKNOWN_MODE

    if str(settings.get("db_status") or "") == "unavailable":
        # The row could not be read, so "off" here would be a guess. Even the blocked
        # audit row names the candidate, so nothing is written about this person.
        return UNKNOWN_MODE
    return job_write_mode(settings["auto_mode"], job_mode)


def refuse_before_gates(settings: dict[str, Any], job_mode: str | None, *,
                        level: str, performer_id: str) -> tuple[str, dict[str, Any] | None]:
    """The mode for this job, and the answer to return when it must stop here."""
    mode = _settings_mode(settings, job_mode)
    if mode not in _MODE_ORDER:
        return mode, _noop(mode, "settings_unavailable")
    if level != "auto" or not performer_id:
        return mode, _noop(mode, "decision_not_auto")
    if mode == "off" and settings["auto_mode_wanted"] == "off":
        return mode, _noop("off", "mode_off")
    return mode, None


SHADOW_VERDICT_NOTE = (
    "SHADOW answers one question per film - would a write have happened, and why - "
    "and keeps that answer as a code on the anonymous decision row. It never writes "
    "a candidate id, a name, a cast list or a proposal: a measurement run must not "
    "become a cast record."
)


def _record_shadow_verdict(conn: Any, *, job_id: str, verdict: str, reason: str) -> bool:
    """Write the SHADOW answer where a person is not named.

    The audit table describes a decision about a performer, so SHADOW does not use
    it at all. The decision row already exists for this job (``store_decision`` ran
    before the gates) and carries no identity in SHADOW, which makes it the safe
    place for the verdict, and a retried job replaces its own row instead of
    inventing a second film.

    The identity-free pilot counters (0056) re-state this job's verdict before the
    row is replaced, so a retried job restates its answer instead of double-counting.
    """
    from common.video_face_decisions import record_auto_gate

    pilot.sync_shadow_verdict(conn, job_id=job_id, verdict=verdict, reason=reason)
    # A missing decision row means the matcher never stored a result for this job;
    # there is nothing to attach the answer to, and inventing a row would be the
    # fake audit entry this design exists to avoid.
    return record_auto_gate(conn, job_id, verdict, reason)


def _record_audit(
    conn: Any,
    *,
    batch_id: str,
    job_id: str,
    video_id: str,
    performer_id: str,
    performer_name: str,
    source_kind: str,
    run_id: str | None,
    mode: str,
    outcome: str,
    reason: str,
    cast_before: list[str],
    cast_after: list[str] | None,
    added_names: list[str],
    cast_action: str | None,
    confirming_source: str | None,
    source_revision: str | None,
    phash_fingerprint: str | None,
    model_version: str | None,
) -> int:
    # Re-state this decision key in the identity-free rejection counters (0056)
    # before the upsert replaces the row, while the per-video advisory lock is
    # held. No-op unless the pilot is enabled.
    pilot.sync_audit_verdict(
        conn, job_id=str(job_id), performer_id=str(performer_id), mode=mode,
        outcome=outcome, reason=reason,
    )
    row = conn.execute(
        """
        INSERT INTO face_cast_decisions_audit (
            batch_id, job_id, video_id, performer_id, performer_name,
            source_kind, run_id, mode, outcome, reason, rule_version,
            cast_before, cast_after, added_names, cast_action,
            confirming_source, source_revision, phash_fingerprint, model_version,
            decided_by
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id, performer_id, mode) DO UPDATE SET
            outcome = EXCLUDED.outcome,
            reason = EXCLUDED.reason,
            cast_before = EXCLUDED.cast_before,
            cast_after = EXCLUDED.cast_after,
            added_names = EXCLUDED.added_names,
            cast_action = EXCLUDED.cast_action,
            confirming_source = COALESCE(EXCLUDED.confirming_source, face_cast_decisions_audit.confirming_source),
            source_revision = COALESCE(EXCLUDED.source_revision, face_cast_decisions_audit.source_revision),
            phash_fingerprint = COALESCE(EXCLUDED.phash_fingerprint, face_cast_decisions_audit.phash_fingerprint),
            model_version = COALESCE(EXCLUDED.model_version, face_cast_decisions_audit.model_version)
        RETURNING decision_id
        """,
        (
            batch_id,
            str(job_id),
            str(video_id),
            str(performer_id),
            str(performer_name),
            str(source_kind or "queue"),
            run_id,
            mode,
            outcome,
            reason,
            RULE_VERSION,
            json.dumps(cast_before, ensure_ascii=False),
            None if cast_after is None else json.dumps(cast_after, ensure_ascii=False),
            json.dumps(added_names, ensure_ascii=False),
            cast_action,
            confirming_source,
            source_revision,
            phash_fingerprint,
            model_version,
            AUTO_CAST_ACTOR,
        ),
    ).fetchone()
    return int(row[0])


def _resolve_performer(conn: Any, performer_id: str) -> tuple[str | None, set[str], str | None]:
    """Canonical name, asserted alias keys, and the identity-ambiguity verdict.

    The conflict judgement lives in :mod:`common.performer_identity_conflicts`
    so the writer, the read-only preview and the impact probe cannot drift, and
    so a conflict is scored against the identity it belongs to instead of
    against any row that happens to share a spelling.
    """
    report = evaluate_identity_conflicts(conn, performer_id)
    return report["canonical"], report["alias_keys"], report["err"]


def _check_opt_in_eligibility(
    conn: Any, performer_id: str, video_id: str, channel_name: str | None, existing_cast: list[str],
    *, lock: bool = True,
) -> str | None:
    # ``lock`` keeps the writer's FOR SHARE read-consistency against revocations;
    # a dry-run passes lock=False, because waiting behind an in-flight revocation
    # would make the read-only preview block on row locks it never needs.
    share = " FOR SHARE" if lock else ""
    perf = conn.execute(
        "SELECT opt_in_enabled, adult_verified, revoked_at "
        "FROM face_cast_eligible_performers WHERE performer_id = %s" + share,
        (str(performer_id),),
    ).fetchone()
    if perf is None or not bool(perf[0]) or not bool(perf[1]) or perf[2] is not None:
        return "performer_not_opted_in"

    mat_key = f"video:{video_id}"
    mat_row = conn.execute(
        "SELECT opt_in_enabled, adult_verified, revoked_at, allow_without_existing_cast "
        "FROM face_cast_eligible_sources WHERE source_key = %s" + share,
        (mat_key,),
    ).fetchone()
    if mat_row is None or not bool(mat_row[0]) or not bool(mat_row[1]) or mat_row[2] is not None:
        return "material_not_opted_in"

    chan_keys = _candidate_channel_keys(video_id, channel_name)
    chan_rows = (
        conn.execute(
            "SELECT opt_in_enabled, adult_verified, revoked_at, allow_without_existing_cast "
            "FROM face_cast_eligible_sources WHERE source_key = ANY(%s)" + share,
            (chan_keys,),
        ).fetchall()
        if chan_keys
        else []
    )
    active_chan = [r for r in chan_rows if bool(r[0]) and bool(r[1]) and r[2] is None]
    if chan_keys and (not active_chan or any(r[2] is not None for r in chan_rows)):
        return "source_not_opted_in"

    if not existing_cast:
        if not bool(mat_row[3]) or (active_chan and not any(bool(r[3]) for r in active_chan)):
            return "source_requires_existing_cast"
    return None


def _ledger_temporal_verdict(
    shadow_payload: dict[str, Any],
) -> tuple[str | None, list[float]]:
    """Refusal from the durable ledger, and the stamps it can actually show.

    ``evidence_ledger`` is only present when a caller read the stored moments, so an
    absent ledger is a refusal rather than a fallthrough: the gate cannot claim two
    separated moments out of nothing. An empty stamp list sends the caller to the
    payload's own observations, which is the pre-ledger shape of a replay.

    A ledger that came back *refused* is answered with the refusal, before the counts:
    a caller that named no run, or whose moments were measured on another film, is told
    which of the two it is, because ``absent`` alone would read as "this film held
    nothing" and hide the caller's own gap.
    """
    from common.video_face_evidence import (
        LEDGER_REFUSAL_FILM_MISMATCH, LEDGER_REFUSAL_TOKEN_REQUIRED)

    ledger = shadow_payload.get("evidence_ledger")
    if not isinstance(ledger, dict):
        return None, []
    refusal = ledger.get("refusal")
    if refusal == LEDGER_REFUSAL_TOKEN_REQUIRED:
        return REASON_RUN_TOKEN_MISSING, []
    if refusal == LEDGER_REFUSAL_FILM_MISMATCH:
        return REASON_EVIDENCE_FILM_MISMATCH, []
    if ledger.get("status") == "absent":
        return "evidence_moments_absent", []
    certified = ledger.get("independent_moment_count")
    if certified is not None and int(certified) < MIN_SUPPORT_FRAMES:
        return "insufficient_temporal_gap", []
    timestamps = [float(moment["timestamp_seconds"])
                  for moment in (ledger.get("moments") or [])
                  if isinstance(moment, dict)
                  and isinstance(moment.get("timestamp_seconds"), (int, float))]
    return None, timestamps


def _check_temporal_support(summary: dict[str, Any], shadow_payload: dict[str, Any]) -> str | None:
    """Whether this film really held two moments far enough apart.

    The durable ledger answers that question when the caller supplies one, and the
    payload's own observations only when it does not. The order matters: an in-memory
    payload is what the run *believes* it measured, and a run whose writes were refused
    or whose rows belong to an earlier attempt believes something the database cannot
    show. Callers that gate a write therefore read the ledger first
    (``evaluate_and_apply_face_cast``), and a ledger that says ``absent`` is a refusal,
    not a pass - the gate cannot claim two separated moments from nothing.
    """
    if int(summary.get("support") or 0) < MIN_SUPPORT_FRAMES:
        return "insufficient_support"
    refusal, timestamps = _ledger_temporal_verdict(shadow_payload)
    if refusal:
        return refusal
    if not timestamps:
        for obs in shadow_payload.get("observations") or []:
            if not isinstance(obs, dict):
                continue
            for key in ("timestamp_s", "timestamp_seconds", "timestamp", "time_s", "ts"):
                val = obs.get(key)
                if isinstance(val, (int, float)) and val >= 0:
                    timestamps.append(float(val))
                    break
    if len(timestamps) >= 2 and (max(timestamps) - min(timestamps)) < MIN_TEMPORAL_GAP_SECONDS:
        return "insufficient_temporal_gap"
    return None


def _check_gallery_and_audit(
    conn: Any, performer_id: str, model_version: str | None,
) -> str | None:
    row = conn.execute(
        "SELECT status, model_version, accepted_reference_count "
        "FROM performer_reference_galleries WHERE performer_id = %s",
        (str(performer_id),),
    ).fetchone()
    if row is None or str(row[0]) != "ready" or int(row[2] or 0) < MIN_GALLERY_REFERENCES:
        return "gallery_not_ready"
    if model_version and str(row[1] or "") != str(model_version):
        return "gallery_model_mismatch"
    freshness = audit_freshness(conn)
    if (
        freshness.get("audit_is_stale")
        or freshness.get("ready_count_mismatch")
        or int(freshness.get("ready_galleries") or 0) < 1
    ):
        return "stale_lookalike_audit"
    excluded = conn.execute(
        "SELECT 1 FROM performer_lookalike_exclusions WHERE performer_id = %s",
        (str(performer_id),),
    ).fetchone()
    if excluded is not None:
        return "lookalike_excluded"
    return None


def _phash_job_for_decision(conn: Any, job_id: str, video_id: str) -> Any:
    """The fingerprint task a face decision was measured on.

    A queued analysis is filed under the pHash job's own id, so that row is the answer.
    A face-only row is not a fingerprint task and never mints one (migration 0059 keeps
    its ledger on the analysis queue instead), so the film's own finished fingerprint job
    is the answer - the same row the gate would have read had the look been part of the
    phash run. Any other unknown id stays unknown: no job, no gate.
    """
    columns = "video_id, state, fingerprint, source_kind, run_id"
    job = conn.execute(
        f"SELECT {columns} FROM video_phash_jobs WHERE id = %s", (str(job_id),),
    ).fetchone()
    if job is not None or face_only.face_only_film(conn, job_id) != str(video_id):
        return job
    return conn.execute(
        f"SELECT {columns} FROM video_phash_jobs WHERE video_id = %s"
        " AND job_kind = ANY(%s) AND state = 'done'"
        " ORDER BY finished_at DESC NULLS LAST, created_at DESC LIMIT 1",
        (str(video_id), list(face_only.LIVE_PHASH_KINDS)),
    ).fetchone()


def _check_job_and_phash(
    conn: Any, job_id: str, video_id: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    job = _phash_job_for_decision(conn, job_id, video_id)
    if job is None or str(job[0]) != str(video_id) or str(job[1]) != "done":
        return None, "queue", None, "phash_job_not_done"
    fp_row = conn.execute(
        "SELECT fingerprint FROM video_fingerprints WHERE video_id = %s AND algorithm = 'PHASH'",
        (str(video_id),),
    ).fetchone()
    current_phash = str(fp_row[0]) if fp_row and fp_row[0] else None
    job_fp = str(job[2]) if job[2] else None
    if not current_phash or (job_fp and current_phash != job_fp):
        return current_phash, str(job[3] or "queue"), job[4], "phash_revision_mismatch"
    return current_phash, str(job[3] or "queue"), (str(job[4]) if job[4] else None), None


def _has_manual_override(conn: Any, video_id: str) -> bool:
    row = conn.execute(
        "SELECT fields FROM video_metadata_overrides WHERE video_id = %s",
        (str(video_id),),
    ).fetchone()
    if row is None:
        return False
    fields = _json_val(row[0], {})
    return isinstance(fields, dict) and "performers" in fields


def _rejected_payload_claim(payload: Any, performer_id: str, alias_keys: set[str]) -> bool:
    """Does a rejected shared proposal name this performer?"""
    payload = _json_val(payload, {})
    if str(payload.get("performer_id") or "") == str(performer_id):
        return True
    # `performer_name` claims carry the name under `candidate`/`normalized`.
    for key in ("performer_name", "candidate", "normalized"):
        if flatten_name(payload.get(key)) in alias_keys:
            return True
    return any(
        flatten_name(item) in alias_keys
        for key in ("candidate_cast", "performer_names", "withheld")
        for item in (payload.get(key) or [])
    )


def _has_rejected_review(conn: Any, video_id: str, alias_keys: set[str]) -> bool:
    """A reviewer who rejected the name keeps that veto in the metadata queue too."""
    rows = conn.execute(
        "SELECT changes FROM metadata_review_proposals "
        "WHERE video_id = %s AND status = 'rejected'",
        (str(video_id),),
    ).fetchall()
    return any(
        flatten_name(name) in alias_keys
        for (raw_changes,) in rows
        for name in _extract_review_performers(raw_changes)
    )


def _has_rejected_claim(
    conn: Any, video_id: str, performer_id: str, alias_keys: set[str],
) -> bool:
    from common.proposals import is_non_human_actor

    cast_rows = conn.execute(
        "SELECT performer_id, performer_name, decided_by FROM video_cast_proposals "
        "WHERE video_id = %s AND status IN ('rejected', 'skipped')",
        (str(video_id),),
    ).fetchall()
    for pid, pname, decided_by in cast_rows:
        if is_non_human_actor(decided_by):
            continue
        if (pid and str(pid) == str(performer_id)) or flatten_name(pname) in alias_keys:
            return True

    prop_rows = conn.execute(
        "SELECT payload, decided_by FROM video_proposals "
        "WHERE video_id = %s AND status IN ('rejected', 'skipped')",
        (str(video_id),),
    ).fetchall()
    if any(
        not is_non_human_actor(decided_by)
        and _rejected_payload_claim(raw_payload, performer_id, alias_keys)
        for raw_payload, decided_by in prop_rows
    ):
        return True
    if _has_rejected_review(conn, str(video_id), alias_keys):
        return True

    tg_rows = conn.execute(
        "SELECT candidate, normalized, performer_id FROM telegram_performer_proposals "
        "WHERE video_id = %s AND status = 'rejected'",
        (str(video_id),),
    ).fetchall()
    return any(
        (pid and str(pid) == str(performer_id))
        or flatten_name(cand) in alias_keys
        or flatten_name(norm) in alias_keys
        for cand, norm, pid in tg_rows
    )


def _names_match_aliases(names: Any, alias_keys: set[str]) -> bool:
    return any(flatten_name(name) in alias_keys for name in (names or []))


_ML_DERIVED_MARKERS = (
    "phash",
    "face_shadow",
    "face-cast",
    "face_cast",
    "automation:face_cast",
    "decision_job_id",
    "ml_decision",
    "auto_cast",
)


def _is_self_derived_text(*values: Any) -> bool:
    for val in values:
        if val is None:
            continue
        blob = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
        low = blob.lower()
        if any(marker in low for marker in _ML_DERIVED_MARKERS):
            return True
    return False


def _provider_key(source: Any) -> str:
    """The trusted provider behind a source label such as ``stashdb:phash``.

    Scrapers record their own provenance (`stashdb:phash`, `theporndb:monitor`),
    and comparing those labels with the trusted set literally would reject every
    real confirmation. Only the provider half is compared, and it must be one of
    the trusted names.
    """
    text = str(source or "").strip().lower()
    if not text:
        return ""
    provider = text.split(":", 1)[0].strip()
    return provider if provider in TRUSTED_CONFIRMATION_SOURCES else ""


def _extract_review_performers(changes: Any) -> list[str]:
    obj = _json_val(changes, {})
    if not isinstance(obj, dict) or "performers" not in obj:
        return []
    val = obj["performers"]
    if isinstance(val, dict):
        val = val.get("after") or val.get("candidate") or []
    return [str(x) for x in val] if isinstance(val, list) else []


def _check_metadata_reviews(conn: Any, video_id: str, alias_keys: set[str]) -> tuple[str | None, bool]:
    """A review confirms only once a person accepted it.

    ``metadata_review_proposals`` holds `pending`, `accepted` and `rejected`; a
    pending row is a suggestion, never consent. Two trusted reviewers naming
    different performers is a conflict, not a majority vote.
    """
    review_rows = conn.execute(
        "SELECT source, external_id, changes FROM metadata_review_proposals "
        "WHERE video_id = %s AND status = 'accepted'",
        (video_id,),
    ).fetchall()
    matched_review: str | None = None
    disagreeing: set[str] = set()
    for src, ext_id, changes in review_rows:
        performers = _extract_review_performers(changes)
        provider = _provider_key(src)
        if not performers or not provider or _is_self_derived_text(ext_id, changes):
            continue
        if _names_match_aliases(performers, alias_keys):
            matched_review = f"metadata_review:{provider}"
        else:
            disagreeing.add(provider)
    if matched_review and disagreeing:
        return None, True
    return matched_review, False


def _check_cast_proposal_confirmation(
    conn: Any, video_id: str, performer_id: str, alias_keys: set[str],
) -> str | None:
    cast_rows = conn.execute(
        "SELECT source, performer_id, performer_name, decided_by, applied_by, decision_job_id, note, evidence "
        "FROM video_cast_proposals "
        "WHERE video_id = %s AND status = 'approved'",
        (video_id,),
    ).fetchall()
    for src, pid, pname, decided_by, applied_by, dec_job_id, note, evidence in cast_rows:
        provider = _provider_key(src)
        # A proposal nobody approved is a suggestion, and the machine that
        # produced it can never approve it.
        if not provider or not str(decided_by or "").strip():
            continue
        if dec_job_id or _is_self_derived_text(decided_by, applied_by, note, evidence):
            continue
        if (pid and str(pid) == str(performer_id)) or flatten_name(pname) in alias_keys:
            return f"cast_proposal:{provider}"
    return None


def _check_video_proposal_confirmation(
    conn: Any, video_id: str, performer_id: str, alias_keys: set[str],
) -> str | None:
    prop_rows = conn.execute(
        "SELECT source, source_ref, decided_by, applied_by, payload, evidence FROM video_proposals "
        "WHERE video_id = %s AND status = 'approved'",
        (video_id,),
    ).fetchall()
    for src, src_ref, decided_by, applied_by, raw_payload, evidence in prop_rows:
        provider = _provider_key(src)
        if not provider or not str(decided_by or "").strip():
            continue
        if _is_self_derived_text(src_ref, decided_by, applied_by, raw_payload, evidence):
            continue
        payload = _json_val(raw_payload, {})
        if (str(payload.get("performer_id") or "") == str(performer_id)
                or flatten_name(payload.get("performer_name")) in alias_keys
                or _names_match_aliases(payload.get("performer_names"), alias_keys)
                or _names_match_aliases(payload.get("candidate_cast"), alias_keys)):
            return f"proposal:{provider}"
    return None


def _external_id_identity(value: Any) -> tuple[str, str]:
    """Split one provider prefix from a scene id: ``stashdb:abc`` -> (``stashdb``, ``abc``)."""
    text = str(value or "").strip()
    low = text.lower()
    for provider in _PROVIDER_ID_PREFIXES:
        marker = f"{provider}:"
        if low.startswith(marker):
            return provider, low[len(marker):].strip()
    return "", low


def _canonical_external_id(value: Any) -> str:
    """Provider-local scene identifier without its explicit provider prefix."""
    return _external_id_identity(value)[1]


def _source_provider_hint(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    provider = text.split(":", 1)[0].strip()
    return provider if provider in _PROVIDER_ID_PREFIXES else ""


def _is_evidence_v2_scene_derived(*values: Any) -> bool:
    """Scene matches found by searching with the candidate's own resolution."""
    for val in values:
        if val is None:
            continue
        blob = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
        low = blob.lower()
        if any(marker in low for marker in _EVIDENCE_V2_SCENE_DERIVED_MARKERS):
            return True
    return False


def _resolution_name_sets(resolution: Any) -> list[list[str]]:
    """Cast lists a resolution recorded, across every writer schema variant.

    Each set is one source's claim about the film's cast; they are kept apart
    because a set that omits the candidate is a contradiction even when another
    set names them.
    """
    sets: list[list[str]] = []
    if not isinstance(resolution, dict):
        return sets
    for key in _RESOLUTION_NAME_KEYS:
        raw = resolution.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = _json_val(raw, None)
        if not isinstance(raw, list):
            continue
        names = [str(item) for item in raw if str(item or "").strip()]
        if names:
            sets.append(names)
    return sets


def _resolution_scene_link(resolution: Any) -> tuple[str, set[str], bool]:
    """The scene id a resolution recorded, its provider hints, and any contradiction.

    Scene ids are provider-local: a ThePornDB ``42`` is not the StashDB ``42``.
    Explicit provider hints come from a prefixed id or a colon-prefixed method/
    source label; generic labels such as ``catalog_scene`` add no hint.
    """
    if not isinstance(resolution, dict):
        return "", set(), False
    identities: list[tuple[str, str]] = []
    for key in _RESOLUTION_SCENE_ID_KEYS:
        value = str(resolution.get(key) or "").strip()
        if value:
            identities.append(_external_id_identity(value))
    if not identities:
        return "", set(), False
    provider, canonical = identities[0]
    conflicting = any(item != identities[0] for item in identities[1:])
    hints = {provider} if provider else set()
    for key in ("method", "source"):
        hint = _source_provider_hint(resolution.get(key))
        if hint:
            hints.add(hint)
    return canonical, hints, conflicting


def _find_independent_confirmation_legacy(
    conn: Any,
    video_row: dict[str, Any],
    performer_id: str,
    alias_keys: set[str],
) -> tuple[str | None, str | None]:
    video_id = str(video_row["id"])
    matched_review, review_conflict = _check_metadata_reviews(conn, video_id, alias_keys)
    if review_conflict:
        return None, "conflicting_metadata_sources"

    scene_src = str(video_row.get("scene_match_source") or "").strip().lower()
    scene_ext = str(video_row.get("scene_match_external_id") or "").strip()
    resolution = _json_val(video_row.get("performer_resolution"), {})
    res_names = resolution.get("performers") or resolution.get("names") or [] \
        if isinstance(resolution, dict) else []
    confirmed = (
        _check_cast_proposal_confirmation(conn, video_id, performer_id, alias_keys)
        or _check_video_proposal_confirmation(conn, video_id, performer_id, alias_keys)
    )
    # An identity conflict is a veto: a proposal cannot overrule it, and a
    # resolution naming somebody else contradicts the candidate even when the
    # resolution never set a status.
    if isinstance(resolution, dict) and str(resolution.get("status") or "").lower() == "conflict":
        return None, "conflicting_metadata_sources"
    if resolution and res_names and not _names_match_aliases(res_names, alias_keys):
        return None, "conflicting_metadata_sources"
    if confirmed:
        return confirmed, None
    if (scene_src in TRUSTED_CONFIRMATION_SOURCES and scene_ext
            and isinstance(resolution, dict)
            and not _is_self_derived_text(resolution.get("source"), resolution.get("method"))):
        res_names = resolution.get("performers") or resolution.get("names") or []
        if _names_match_aliases(res_names, alias_keys):
            return f"scene_match:{scene_src}:{scene_ext}", None
        if res_names and not matched_review:
            return None, "conflicting_metadata_sources"

    if matched_review:
        return matched_review, None
    return None, "no_independent_confirmation"


def _find_independent_confirmation_v2(
    conn: Any,
    video_row: dict[str, Any],
    performer_id: str,
    alias_keys: set[str],
) -> tuple[str | None, str | None]:
    """Evidence-v2 confirmation: real writer schemas, provider labels, scene tie.

    Same abstention rule as before - missing provenance, a contradiction or an
    ambiguity never resolves in favour of the write - and strictly narrower on
    every axis that could loosen independence: the scene route needs the link to
    a trusted provider, the *same* scene the video currently carries, cast names
    recorded with that scene, and provenance free of ML/fingerprint markers.
    """
    video_id = str(video_row["id"])
    matched_review, review_conflict = _check_metadata_reviews(conn, video_id, alias_keys)
    if review_conflict:
        return None, "conflicting_metadata_sources"

    resolution = _json_val(video_row.get("performer_resolution"), {})
    name_sets = _resolution_name_sets(resolution)
    matching = any(_names_match_aliases(names, alias_keys) for names in name_sets)
    contradicting = any(
        names and not _names_match_aliases(names, alias_keys) for names in name_sets
    )
    scene_src = str(video_row.get("scene_match_source") or "").strip()
    scene_ext = str(video_row.get("scene_match_external_id") or "").strip()
    scene_provider = _provider_key(scene_src)
    scene_ext_provider, scene_id = _external_id_identity(scene_ext)
    res_scene, res_providers, res_scene_conflict = _resolution_scene_link(resolution)
    scene_provider_conflict = bool(
        scene_provider and scene_ext_provider and scene_ext_provider != scene_provider
    )
    resolution_provider_conflict = bool(scene_provider) and (
        len(res_providers) > 1
        or any(hint != scene_provider for hint in res_providers)
    )
    # The resolution references a concrete scene; if that is not the scene the
    # video carries now (same provider and id), the recorded cast does not
    # describe this film's match.
    stale_scene_link = bool(res_scene) and (
        res_scene != scene_id
        or res_scene_conflict
        or scene_provider_conflict
        or resolution_provider_conflict
    )
    confirmed = (
        _check_cast_proposal_confirmation(conn, video_id, performer_id, alias_keys)
        or _check_video_proposal_confirmation(conn, video_id, performer_id, alias_keys)
    )
    # Identity conflicts and stale scene provenance are vetoes before anything
    # else may confirm: abstention is the answer when metadata disagrees.
    if isinstance(resolution, dict) and str(resolution.get("status") or "").lower() == "conflict":
        return None, "conflicting_metadata_sources"
    if contradicting or stale_scene_link:
        return None, "conflicting_metadata_sources"
    if confirmed:
        return confirmed, None
    if (scene_provider and scene_id and isinstance(resolution, dict) and matching
            and res_scene
            and not _is_self_derived_text(scene_src, resolution.get("source"),
                                          resolution.get("method"))
            and not _is_evidence_v2_scene_derived(
                scene_src, resolution.get("source"), resolution.get("method"))):
        return f"scene_match:{scene_provider}:{scene_id}", None

    if matched_review:
        return matched_review, None
    return None, "no_independent_confirmation"


def _find_independent_confirmation(
    conn: Any,
    video_row: dict[str, Any],
    performer_id: str,
    alias_keys: set[str],
) -> tuple[str | None, str | None]:
    """The independent-metadata confirmation gate, shared by dry-run and auto.

    The flag is read per evaluation so the preview and the writer in one process
    always take the same branch on the same row (dry-run/auto parity).
    """
    if independent_metadata_evidence_enabled():
        return _find_independent_confirmation_v2(conn, video_row, performer_id, alias_keys)
    return _find_independent_confirmation_legacy(conn, video_row, performer_id, alias_keys)


def _video_identity(conn: Any, video_row: dict[str, Any], performer_id: str) -> dict:
    """Allow unrelated aliases only for an independently credited, single exact id."""
    if not (bound_alias_scope_enabled() and identity_link_evidence_enabled()
            and independent_metadata_evidence_enabled()):
        return evaluate_identity_conflicts(conn, performer_id)
    exact = _exact_scene_credit(conn, video_row, performer_id)
    return evaluate_identity_conflicts(conn, performer_id, exact_credit=exact)


def _credited_provider_identity(conn: Any, provider: str, source_id: str) -> str:
    """The active catalogue row a provider's own performer id names, else ``""``.

    Resolved by ``(source, source_id)`` - the columns the provider wrote - rather
    than by treating the reference as a row id. A provider id and a local row id
    are different things even when one row's primary key happens to be built from
    the other, and this read must follow the provider's assertion.
    """
    rows = conn.execute(
        "SELECT id FROM performer_catalog WHERE active = TRUE AND source = %s "
        "AND source_id = %s LIMIT 2",
        (provider, source_id),
    ).fetchall()
    return str(rows[0][0]) if len(rows) == 1 else ""


def _exact_scene_credit(conn: Any, video_row: dict[str, Any], performer_id: str) -> dict | None:
    """The single person a provider payload credited, identified by that provider's id.

    Returns ``{"name", "provider", "source_id"}`` - the identity as the provider
    stated it, not as this hub stored it - or ``None`` to abstain. Missing,
    contradictory or name-only evidence abstains, so the alias gate keeps blocking.
    """
    resolution = _json_val(video_row.get("performer_resolution"), {})
    provider = _provider_key(video_row.get("scene_match_source"))
    names = resolution.get(SCENE_CAST_EVIDENCE_KEY) if isinstance(resolution, dict) else None
    if not isinstance(names, list) or len(names) != 1 or not isinstance(names[0], str):
        return None
    canonical = flatten_name(names[0])
    if (not isinstance(resolution, dict) or resolution.get("status") != "resolved"
            or not provider
            or resolution.get("source") != "fingerprint_scene"
            or _provider_key(resolution.get("method")) != provider
            or not canonical):
        return None
    # An internal binding the resolution recorded may not contradict the row under
    # review. It is never the proof: those ids can be derived from a name, and an
    # enrichment that guessed a row is exactly what this gate must not trust.
    internal = resolution.get("performer_ids")
    if (isinstance(internal, list) and internal
            and [str(item or "") for item in internal] != [str(performer_id)]):
        return None
    refs = resolution.get("external_ids")
    if not isinstance(refs, list) or len(refs) != len(names):
        return None
    credit_provider, _, source_id = str(refs[0] or "").strip().partition(":")
    credit_provider = credit_provider.strip().casefold()
    source_id = source_id.strip()
    if credit_provider != provider or not source_id:
        return None
    if _credited_provider_identity(conn, credit_provider, source_id) != str(performer_id):
        return None
    source, err = _find_independent_confirmation_v2(conn, video_row, performer_id, {canonical})
    if err or not source or not source.startswith("scene_match:"):
        return None
    return {"name": names[0], "provider": credit_provider, "source_id": source_id}


def _source_revision(video_row: dict[str, Any], phash: str | None, canonical: str) -> str:
    parts = [
        str(video_row["id"]),
        str(phash or ""),
        str(video_row.get("scene_match_source") or ""),
        str(video_row.get("scene_match_external_id") or ""),
        canonical,
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


TERMINAL_AUTO_OUTCOMES = frozenset({"applied", "already_in_cast", "reverted", "revert_conflict"})


def _already_recorded_auto_apply(conn: Any, job_id: str, performer_id: str) -> dict[str, Any] | None:
    """One job decides about one performer once, whatever the cameras saw.

    Replaying a job used to re-apply a cast that a person had already reverted,
    or overwrite the record of a conflict. Any recorded decision for the same
    job, performer and mode is therefore returned as it stands: the audit says
    what happened, and only the operator's own paths (an explicit revert, or a
    new job) change it.
    """
    row = conn.execute(
        "SELECT decision_id, outcome, cast_before, cast_after, added_names, cast_action,"
        " reverted_at "
        "FROM face_cast_decisions_audit "
        "WHERE job_id = %s AND performer_id = %s AND mode = 'auto'",
        (str(job_id), str(performer_id)),
    ).fetchone()
    if row is None or str(row[1]) not in TERMINAL_AUTO_OUTCOMES:
        return None
    outcome = str(row[1])
    if outcome == "reverted" or row[6] is not None:
        replayed = "already_reverted"
    elif outcome == "applied":
        replayed = "already_applied"
    else:
        replayed = outcome
    return {
        "action": "noop",
        "outcome": replayed,
        "decision_id": int(row[0]),
        "cast_before": _json_val(row[2], []),
        "cast_after": _json_val(row[3], []),
        "added": _json_val(row[4], []),
        "cast_action": row[5],
        "changed": False,
    }


def _block_result(
    conn: Any,
    *,
    batch_id: str,
    job_id: str,
    video_id: str,
    performer_id: str,
    performer_name: str,
    source_kind: str,
    run_id: str | None,
    mode: str,
    reason: str,
    cast_before: list[str],
    phash_fp: str | None,
    model_version: str | None,
    source_revision: str | None = None,
) -> dict[str, Any]:
    if mode == "shadow":
        _record_shadow_verdict(conn, job_id=job_id, verdict="blocked", reason=reason)
        return {
            "action": "blocked",
            "outcome": "blocked",
            "reason": reason,
            "changed": False,
            "mode": mode,
        }
    decision_id = _record_audit(
        conn,
        batch_id=batch_id,
        job_id=job_id,
        video_id=video_id,
        performer_id=performer_id,
        performer_name=performer_name,
        source_kind=source_kind,
        run_id=run_id,
        mode=mode,
        outcome="blocked",
        reason=reason,
        cast_before=cast_before,
        cast_after=None,
        added_names=[],
        cast_action=None,
        confirming_source=None,
        source_revision=source_revision,
        phash_fingerprint=phash_fp,
        model_version=model_version,
    )
    return {
        "action": "blocked",
        "outcome": "blocked",
        "reason": reason,
        "decision_id": decision_id,
        "changed": False,
        "mode": mode,
    }


def _collect_block_reason(
    conn: Any,
    *,
    video_row: dict[str, Any],
    performer_id: str,
    alias_keys: set[str],
    current_cast: list[str],
    summary: dict[str, Any],
    shadow_payload: dict[str, Any],
    job_err: str | None,
    perf_err: str | None,
    model_version: str | None,
    lock: bool = True,
) -> str | None:
    video_id = str(video_row["id"])
    reason = (
        job_err
        or perf_err
        or _check_temporal_support(summary, shadow_payload)
        or _check_opt_in_eligibility(
            conn, performer_id, video_id, video_row.get("channel_name"), current_cast,
            lock=lock,
        )
        or _check_gallery_and_audit(conn, performer_id, model_version)
    )
    if reason:
        return reason
    combined_text = " ".join(
        str(video_row.get(k) or "") for k in ("title", "source_text", "source_filename")
    )
    if _PROMO_OR_COMPILATION_RE.search(combined_text):
        return "promo_or_compilation_excluded"
    if _has_manual_override(conn, video_id):
        return "manual_override_present"
    if _has_rejected_claim(conn, video_id, performer_id, alias_keys):
        return "rejected_or_skipped_claim"
    return None


def cast_supplement_action(current_cast: list[str]) -> str:
    """Which supplement this write is: the film's first name, or an added one.

    One definition, read by the writer and by the preview, so the answer an
    operator sees before a write is the label the audit carries after it.
    """
    return "cast_widened" if current_cast else "cast_first"


def _write_or_simulate_cast(
    conn: Any,
    *,
    mode: str,
    batch_id: str,
    job_id: str,
    video_id: str,
    performer_id: str,
    display_name: str,
    alias_keys: set[str],
    channel_name: str | None,
    source_kind: str,
    run_id: str | None,
    current_cast: list[str],
    confirming_source: str | None,
    src_rev: str,
    phash_fp: str | None,
    model_version: str | None,
) -> dict[str, Any]:
    cast_after = [*current_cast, display_name]
    cast_action = cast_supplement_action(current_cast)
    if mode == "shadow":
        _record_shadow_verdict(conn, job_id=job_id, verdict="would_apply",
                               reason="shadow_simulated")
        return {
            "action": "shadow_would_apply",
            "outcome": "shadow_would_apply",
            "reason": "shadow_simulated",
            "cast_action": cast_action,
            "changed": False,
            "mode": "shadow",
        }

    # Serialize cleanly against concurrent POST /stop or opt-in revocations before writing.
    conn.execute("SELECT id FROM face_cast_settings WHERE id = 1 FOR SHARE")
    live_settings = load_face_cast_settings(conn)
    recheck_err = (
        ("kill_switch_off" if live_settings["auto_mode"] != "auto" or not live_settings["auto_apply_enabled"] else None)
        or _check_opt_in_eligibility(conn, performer_id, video_id, channel_name, current_cast)
        or ("manual_override_present" if _has_manual_override(conn, video_id) else None)
        or ("rejected_or_skipped_claim" if _has_rejected_claim(conn, video_id, performer_id, alias_keys) else None)
    )
    if recheck_err:
        return _block_result(
            conn,
            batch_id=batch_id,
            job_id=job_id,
            video_id=video_id,
            performer_id=performer_id,
            performer_name=display_name,
            source_kind=source_kind,
            run_id=run_id,
            mode="auto",
            reason=recheck_err,
            cast_before=current_cast,
            phash_fp=phash_fp,
            model_version=model_version,
            source_revision=src_rev,
        )

    # Pilot quota (0056): one conditional UPDATE reserves this successful write.
    # Disabled pilot returns allowed immediately, so pre-pilot behaviour is intact;
    # a rolled-back transaction gives the quota back because the counter lives in
    # this same transaction. Reverts never refund it - the cap bounds the blast
    # radius of the pilot, not its net effect.
    cap_ok, cap_state = pilot.consume_apply_quota(conn)
    if not cap_ok:
        return _block_result(
            conn,
            batch_id=batch_id,
            job_id=job_id,
            video_id=video_id,
            performer_id=performer_id,
            performer_name=display_name,
            source_kind=source_kind,
            run_id=run_id,
            mode="auto",
            reason="pilot_apply_cap_reached",
            cast_before=current_cast,
            phash_fp=phash_fp,
            model_version=model_version,
            source_revision=src_rev,
        )

    conn.execute(
        "UPDATE videos SET performers = %s::jsonb WHERE id = %s",
        (json.dumps(cast_after, ensure_ascii=False), video_id),
    )
    decision_id = _record_audit(
        conn,
        batch_id=batch_id,
        job_id=job_id,
        video_id=video_id,
        performer_id=performer_id,
        performer_name=display_name,
        source_kind=source_kind,
        run_id=run_id,
        mode="auto",
        outcome="applied",
        reason="auto_applied",
        cast_before=current_cast,
        cast_after=cast_after,
        added_names=[display_name],
        cast_action=cast_action,
        confirming_source=confirming_source,
        source_revision=src_rev,
        phash_fingerprint=phash_fp,
        model_version=model_version,
    )
    return {
        "action": "applied",
        "outcome": "applied",
        "reason": "auto_applied",
        "decision_id": decision_id,
        "added": [display_name],
        "cast_before": current_cast,
        "cast_after": cast_after,
        "cast_action": cast_action,
        "confirming_source": confirming_source,
        "changed": True,
        "mode": "auto",
    }


def _in_current_cast(current_cast: list[str], alias_keys: set[str]) -> bool:
    """Is the matcher's candidate already named in this film's cast?"""
    return any(flatten_name(name) in alias_keys for name in current_cast)


def _record_already_in_cast(
    conn: Any,
    *,
    mode: str,
    batch_id: str,
    job_id: str,
    video_id: str,
    performer_id: str,
    performer_name: str,
    source_kind: str,
    run_id: str | None,
    current_cast: list[str],
    src_rev: str,
    phash_fp: str | None,
    model_version: str | None,
) -> dict[str, Any]:
    """Nothing to do: the person is there. SHADOW records the answer only."""
    if mode == "shadow":
        _record_shadow_verdict(conn, job_id=job_id, verdict="already_in_cast",
                               reason="already_in_cast")
        return {
            "action": "already_in_cast",
            "outcome": "already_in_cast",
            "reason": "already_in_cast",
            "changed": False,
            "mode": mode,
        }
    decision_id = _record_audit(
        conn,
        batch_id=batch_id,
        job_id=job_id,
        video_id=video_id,
        performer_id=performer_id,
        performer_name=performer_name,
        source_kind=source_kind,
        run_id=run_id,
        mode=mode,
        outcome="already_in_cast",
        reason="already_in_cast",
        cast_before=current_cast,
        cast_after=current_cast,
        added_names=[],
        cast_action=None,
        confirming_source=None,
        source_revision=src_rev,
        phash_fingerprint=phash_fp,
        model_version=model_version,
    )
    return {
        "action": "already_in_cast",
        "outcome": "already_in_cast",
        "reason": "already_in_cast",
        "decision_id": decision_id,
        "changed": False,
        "mode": mode,
    }


def _gate_inputs(
    conn: Any, *, job_id: str, video_id: str, video_row: dict[str, Any],
) -> dict[str, Any]:
    """The shared per-film inputs every gate reads: current cast and job state."""
    current_cast = cast_names(video_row.get("performers"))
    phash_fp, source_kind, run_id, job_err = _check_job_and_phash(conn, job_id, video_id)
    return {
        "current_cast": current_cast,
        "phash_fp": phash_fp,
        "source_kind": source_kind,
        "run_id": run_id,
        "job_err": job_err,
        "batch_id": run_id or f"job:{job_id}",
    }


def evaluate_cast_qualification(
    conn: Any,
    *,
    video_row: dict[str, Any],
    job_id: str,
    summary: dict[str, Any],
    shadow_payload: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    lock: bool = True,
) -> dict[str, Any]:
    """The one gate chain, shared by the auto write path and the dry-run preview.

    Read-only. It resolves the performer, walks the hard gates, checks whether the
    candidate is already cast, and looks for the independent confirmation, then
    reports the first verdict that stops this film or ``would_apply`` together with
    the confirming source. Recording, capping and writing stay with the caller,
    which is the only place that knows the effective mode - a dry-run and the auto
    writer therefore cannot drift apart, because they run this same code. The
    caller still owes the mode mirroring (flags, kill switch, replay, quota state);
    ``lock=False`` is the dry-run variant that reads the opt-in rows without row
    locks and can therefore go stale against a concurrent revocation.
    """
    performer_id = str(summary.get("performer_id") or "").strip()
    level = str(summary.get("level") or "no_result")
    model_version = str(shadow_payload.get("model_version") or "").strip() or None
    inputs = inputs or _gate_inputs(
        conn, job_id=job_id, video_id=str(video_row["id"]), video_row=video_row,
    )
    base = {"performer_id": performer_id, "model_version": model_version, **inputs}
    if level != "auto" or not performer_id:
        return {**base, "verdict": "not_auto", "reason": "decision_not_auto",
                "display_name": performer_id, "alias_keys": set(), "src_rev": None}

    identity = _video_identity(conn, video_row, performer_id)
    canonical, alias_keys, perf_err = identity["canonical"], identity["alias_keys"], identity["err"]
    display_name = canonical or performer_id
    src_rev = _source_revision(video_row, inputs["phash_fp"], display_name)
    verdict = {**base, "display_name": display_name, "alias_keys": alias_keys, "src_rev": src_rev}

    block_reason = _collect_block_reason(
        conn,
        video_row=video_row,
        performer_id=performer_id,
        alias_keys=alias_keys,
        current_cast=inputs["current_cast"],
        summary=summary,
        shadow_payload=shadow_payload,
        job_err=inputs["job_err"],
        perf_err=perf_err,
        model_version=model_version,
        lock=lock,
    )
    if block_reason:
        return {**verdict, "verdict": "blocked", "reason": block_reason}
    if _in_current_cast(inputs["current_cast"], alias_keys):
        return {**verdict, "verdict": "already_in_cast", "reason": "already_in_cast"}
    confirming_source, conf_err = _find_independent_confirmation(
        conn, video_row, performer_id, alias_keys,
    )
    if conf_err:
        return {**verdict, "verdict": "blocked", "reason": conf_err}
    return {**verdict, "verdict": "would_apply", "reason": None,
            "confirming_source": confirming_source}


# Columns a stored decision carries; enough to re-run the gate chain read-only.
_DECISION_SELECT = (
    "SELECT job_id, video_id, model_version, level, performer_id, support, run_token "
    "FROM video_face_decisions WHERE {where} ORDER BY created_at DESC LIMIT 1"
)


def _refused_ledger(ledger: dict[str, Any], reason: str) -> dict[str, Any]:
    """A ledger the caller may not count: nothing certified, no moments, and why.

    The identity fields (job, film, run) stay on the answer so a reviewer can see what
    was refused, while every count the gate would have used goes back to unknown - the
    same shape ``load_moment_ledger`` gives its own refusals.
    """
    from common.video_face_evidence import LEDGER_ABSENT

    return {**ledger, "refusal": reason, "status": LEDGER_ABSENT,
            "independent_moment_count": None, "moments": [], "crops_retained": 0,
            "crops_missing": 0}


def _decision_run_token(run_token: Any) -> str | None:
    """The token a decision path may read under: a real one, or nothing at all.

    ``normalize_run_token`` refuses a value that is not a token, which is right for a
    writer - a row must not be stamped with garbage - and wrong for a read. A caller that
    hands the gate a malformed label has named no run, and naming no run is a refusal the
    gate reports, not an exception on the way to one.
    """
    from common.face_run_attribution import normalize_run_token

    try:
        return normalize_run_token(run_token)
    except ValueError:
        return None


def bind_ledger_film(ledger: dict[str, Any], *, video_id: str | None) -> dict[str, Any]:
    """Keep a run's ledger only while it is a ledger about the film being decided.

    A token names one attempt, and an attempt belongs to one task and one film, so
    ``run_token`` alone cannot answer "these moments are about *this* film". Moments this
    run wrote for a different film are found by the exact-token read - they are really
    its rows - and they certify nothing about the film a cast is being added to. A
    refusal already on the ledger is kept; this only ever adds one.
    """
    from common.video_face_evidence import LEDGER_REFUSAL_FILM_MISMATCH

    if not isinstance(ledger, dict) or ledger.get("refusal"):
        return ledger
    film = str(ledger.get("video_id") or "").strip()
    wanted = str(video_id or "").strip()
    if film and wanted and film != wanted:
        return _refused_ledger(ledger, LEDGER_REFUSAL_FILM_MISMATCH)
    return ledger


def evidence_replay(conn: Any, job_id: str, model_version: Any,
                    run_token: str | None = None, *,
                    video_id: str | None = None) -> dict[str, Any]:
    """The gate input rebuilt from what the run left behind.

    The frame directory is gone by the time a stored decision is replayed, so the
    evidence ledger is the only durable record of *when* the faces appeared. Reading
    it - instead of handing the gate an empty observation list, which it can only
    pass - is what makes a replay mean something. ``observations`` carries the
    certified stamps so the production gap rule still runs on real numbers, and
    ``evidence_ledger`` carries the absent/zero distinction.

    The read is the strict one: it happens under the run token the caller names, for the
    film the caller names, and under no other authority. A replay that names no run -
    missing, empty or blank - is refused rather than answered from the newest ledger on
    the job, and so is a replay pointed at rows a different attempt wrote. The pre-0060
    rows that name no run are refused here as well: they are the history a reviewer of
    this film gets to see through the display read (``TOKEN_POLICY_LEGACY``), not proof
    that the decision being replayed ever measured anything.
    """
    from common.video_face_evidence import TOKEN_POLICY_REQUIRED, load_moment_ledger

    ledger = bind_ledger_film(
        load_moment_ledger(conn, job_id, run_token=_decision_run_token(run_token),
                           run_token_policy=TOKEN_POLICY_REQUIRED),
        video_id=video_id)
    return {"model_version": str(model_version or ""),
            "observations": [{"timestamp_seconds": item["timestamp_seconds"]}
                             for item in ledger["moments"]
                             if item["timestamp_seconds"] is not None],
            "evidence_ledger": ledger}


def _decision_payloads(
    conn: Any, *, job_id: str | None, video_id: str | None,
    run_token: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str | None] | None:
    row = None
    if job_id:
        row = conn.execute(_DECISION_SELECT.format(where="job_id = %s"), (str(job_id),)).fetchone()
    elif video_id:
        row = conn.execute(_DECISION_SELECT.format(where="video_id = %s"), (str(video_id),)).fetchone()
    if row is None:
        return None
    summary = {"level": str(row[3] or "no_result"), "performer_id": str(row[4] or ""),
               "support": int(row[5] or 0)}
    stored_job = str(row[0]) if row[0] is not None else None
    # The decision row carries the run it was made on, which is the token a replay of
    # that decision has to read under. A caller that names its own run is asking about
    # its own attempt, so its token wins and a foreign decision row simply has no
    # ledger under it; neither case ever reaches "whatever is newest on this job".
    token = _decision_run_token(run_token if run_token is not None else row[6])
    film = str(video_id or row[1] or "").strip()
    return summary, evidence_replay(conn, stored_job or "", row[2], run_token=token,
                                    video_id=film or None), stored_job


def _dry_run_resolve_targets(
    conn: Any, job_id: str, video_id: str,
    summary: dict[str, Any] | None, shadow_payload: dict[str, Any] | None,
    run_token: str | None = None,
) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve (target_job, target_video, summary, shadow_payload, early_answer).

    ``early_answer`` is set when the identifiers or payloads cannot be resolved;
    the caller returns it verbatim.
    """
    target_video, target_job = str(video_id or "").strip(), str(job_id or "").strip()
    if summary is None or shadow_payload is None:
        payloads = _decision_payloads(conn, job_id=target_job or None,
                                      video_id=target_video or None,
                                      run_token=run_token)
        if payloads is None:
            return target_job, target_video, None, None, {
                "status": "not_found", "verdict": "blocked", "reason": "decision_not_recorded",
                "job_id": target_job or None, "video_id": target_video or None}
        summary, shadow_payload, stored_job = payloads
        target_job = target_job or stored_job or ""
    elif target_video and not target_job:
        # A handed-in summary still needs the job the auto writer would have run
        # under; the latest stored decision for this film is that job. Without
        # one the gate's own "phash_job_not_done" refusal is the honest answer,
        # so no synthetic job id is invented.
        payloads = _decision_payloads(conn, job_id=None, video_id=target_video)
        if payloads is not None:
            target_job = payloads[2] or ""
    if not target_video:
        stored = conn.execute(
            "SELECT video_id FROM video_face_decisions WHERE job_id = %s", (target_job,)
        ).fetchone()
        if stored is None:
            return target_job, target_video, summary, shadow_payload, {
                "status": "not_found", "verdict": "blocked",
                "reason": "decision_not_recorded", "job_id": target_job or None,
                "video_id": None}
        target_video = str(stored[0])
    return target_job, target_video, summary, shadow_payload, None


def dry_run_cast_qualification(
    conn: Any,
    *,
    job_id: str | None = None,
    video_id: str | None = None,
    summary: dict[str, Any] | None = None,
    shadow_payload: dict[str, Any] | None = None,
    run_token: str | None = None,
) -> dict[str, Any]:
    """What the auto path would record for one film, with nothing written.

    Same gate chain as ``evaluate_and_apply_face_cast`` (shared code, not shared
    copy), and the same early refusals around it: effective flags and kill
    switch, the auto replay guard and the pilot cap state (read, never
    consumed). A plain read: no advisory lock, no row locks, no audit row, no
    counters and no quota - so a revocation racing this call can make the
    answer stale until the next one. Answers use the stored decision row - and
    the job it was recorded for - when no live summary is handed in.

    ``run_token`` names the run a preview stands in for. It decides which attempt's
    ledger a stored-only replay reads, exactly as the writer would: no token, the newest
    rows on the job, and the pre-0060 rows that name no run certify nothing. A preview
    handed a live summary still grades that payload, because asking "what would this
    measurement do" is the reason a caller supplies one - and a preview cannot write.
    """
    if not job_id and not video_id:
        raise ValueError("dry_run_cast_qualification needs job_id or video_id")
    target_job, target_video, summary, shadow_payload, early = _dry_run_resolve_targets(
        conn, str(job_id or ""), str(video_id or ""), summary, shadow_payload,
        run_token=run_token)
    if early is not None:
        return early

    vrow = conn.execute(
        "SELECT id, title, channel_name, performers, scene_match_source, "
        "scene_match_external_id, source_text, source_filename, performer_resolution "
        "FROM videos WHERE id = %s",
        (target_video,),
    ).fetchone()
    if vrow is None:
        return {"status": "not_found", "verdict": "blocked", "reason": "unknown_video",
                "job_id": target_job or None, "video_id": target_video}
    video_row = {"id": str(vrow[0]), "title": vrow[1], "channel_name": vrow[2],
                 "performers": vrow[3], "scene_match_source": vrow[4],
                 "scene_match_external_id": vrow[5], "source_text": vrow[6],
                 "source_filename": vrow[7], "performer_resolution": vrow[8]}

    # Mirror everything evaluate_and_apply_face_cast checks before and after the
    # shared chain, so a preview that says "would_apply" answers the same "yes"
    # the writer would give under the effective flags.
    settings = load_face_cast_settings(conn)
    _mode, refusal = refuse_before_gates(
        settings, None, level=str(summary.get("level") or "no_result"),
        performer_id=str(summary.get("performer_id") or "").strip(),
    )
    if refusal is not None:
        return {"status": "ok", "verdict": "blocked", "reason": refusal["reason"],
                "job_id": target_job or None, "video_id": target_video,
                "would_add": False, "mode": refusal.get("mode")}
    mode = _mode
    if mode == "off" and settings["auto_mode_wanted"] != "off":
        return {"status": "ok", "verdict": "blocked", "reason": "kill_switch_off",
                "job_id": target_job or None, "video_id": target_video,
                "would_add": False, "mode": "auto" if settings["auto_mode_wanted"] == "auto" else mode}

    q = evaluate_cast_qualification(
        conn, video_row=video_row,
        job_id=target_job,
        summary=summary,
        # A preview of a live payload stays a preview: it grades what the caller handed
        # in, which is the point of asking before a run files anything. Only the stored
        # replay above is token-bound, and nothing here can write.
        shadow_payload=shadow_payload,
        lock=False,
    )
    verdict = q["verdict"]
    result = {
        "status": "ok",
        "verdict": verdict,
        "reason": q["reason"],
        "job_id": target_job or None,
        "video_id": target_video,
        "batch_id": q["batch_id"] if target_job else None,
        "source_kind": q["source_kind"],
        "confirming_source": q.get("confirming_source"),
        "would_add": verdict == "would_apply",
        "mode": mode,
        # The shape of the supplement, not just that one would happen: whether this
        # is the film's first cast name or another one, and what the film holds now.
        "cast_before": list(q["current_cast"]),
        "cast_action": (cast_supplement_action(q["current_cast"])
                        if verdict == "would_apply" else None),
        "would_add_names": ([q["display_name"]] if verdict == "would_apply"
                            and "display_name" in q else []),
    }
    if mode == "auto":
        def _refuse(**override: Any) -> dict[str, Any]:
            # A refusal after the chain still ran must also take back the disclosed
            # supplement, or the preview would describe a write it just denied.
            result.update({"would_add": False, "cast_action": None, "would_add_names": [],
                           **override})
            return result

        existing = _already_recorded_auto_apply(conn, target_job or "", q["performer_id"])
        if existing is not None:
            return _refuse(verdict=existing["outcome"], reason=existing["outcome"],
                           decision_id=existing["decision_id"])
        if verdict == "would_apply" and settings.get("pilot_enabled") and (
                settings.get("pilot_applies_remaining") is None
                or settings["pilot_applies_remaining"] <= 0):
            # The writer's conditional UPDATE would refuse this write; the cap is
            # reported, never consumed, by the preview.
            return _refuse(verdict="blocked", reason="pilot_apply_cap_reached")
    return result


def dry_run_recent_qualifications(
    conn: Any, *, limit: int = 100, hours: int | None = None, source: str | None = None,
) -> dict[str, Any]:
    """Run the shared gate chain over recent stored decisions, read-only.

    Aggregated by verdict and gate reason so a cohort can be assessed without a
    hand-built label file; the per-item list carries ids and codes only, never a
    name. This is the dry-run twin of the auto path: same code and same flag
    mirroring, so the answer is the answer auto would take on this data.
    ``hours`` and ``source`` are validated here, not trusted from callers.
    """
    clamped = max(1, min(200, int(limit)))
    if hours is not None:
        try:
            window = int(hours)
        except (TypeError, ValueError):
            raise ValueError("hours must be an integer number of hours") from None
        if not 1 <= window <= MAX_DRY_RUN_HOURS:
            raise ValueError(f"hours must be between 1 and {MAX_DRY_RUN_HOURS}")
    else:
        window = None
    if source is not None and source != "all" and source not in _DRY_RUN_SOURCES:
        raise ValueError(f"source must be one of 'all' or {sorted(_DRY_RUN_SOURCES)}")
    where = "WHERE d.level = 'auto' AND d.performer_id IS NOT NULL"
    params: list[Any] = []
    if window is not None:
        where += " AND d.created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)"
        params.append(window)
    if source and source != "all":
        where += " AND j.source_kind = %s"
        params.append(str(source))
    rows = conn.execute(
        f"SELECT d.job_id, d.video_id, d.model_version, d.level, d.performer_id, d.support, "
        f"d.run_token "
        f"FROM video_face_decisions d {PHASH_JOB_OF_DECISION} "
        f"{where} ORDER BY d.created_at DESC LIMIT %s",
        (face_only.FACE_ONLY_SOURCE, list(face_only.LIVE_PHASH_KINDS),
         *params, clamped),
    ).fetchall()

    skipped_shadow_rows = conn.execute(
        f"SELECT count(*) FROM video_face_decisions d {PHASH_JOB_OF_DECISION} "
        "WHERE d.level = 'auto' AND d.performer_id IS NULL"
        + (" AND d.created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)"
           if window is not None else "")
        + (" AND j.source_kind = %s" if source and source != "all" else ""),
        (face_only.FACE_ONLY_SOURCE, list(face_only.LIVE_PHASH_KINDS),
         *params)).fetchone()

    by_verdict: dict[str, int] = {}
    by_reason: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for job_id, row_video_id, model_version, level, performer_id, support, token in rows:
        summary = {"level": str(level or "no_result"), "performer_id": str(performer_id or ""),
                   "support": int(support or 0)}
        result = dry_run_cast_qualification(
            conn, job_id=str(job_id), video_id=str(row_video_id),
            summary=summary,
            # Each stored decision is replayed on the run it names and the film it names,
            # so a cohort never borrows the moments of a newer attempt - or of a run it
            # cannot name - to look qualified.
            shadow_payload=evidence_replay(conn, str(job_id), model_version,
                                           run_token=token, video_id=str(row_video_id)),
        )
        verdict = str(result["verdict"])
        reason = str(result.get("reason") or "would_apply")
        by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
        by_reason[reason] = by_reason.get(reason, 0) + 1
        items.append({"job_id": str(job_id), "video_id": str(row_video_id),
                      "verdict": verdict, "reason": None if verdict == "would_apply" else reason,
                      # Which supplement a "would_apply" is: writing the film's first name
                      # needs its own consent, so the cohort view has to tell the two apart.
                      # A code, never a name - the projection stays identity-free.
                      "cast_action": result.get("cast_action")})
    return {
        "evaluated": len(rows),
        "skipped_no_identity_rows": int(skipped_shadow_rows[0] or 0),
        "by_verdict": by_verdict,
        "by_reason": by_reason,
        "items": items,
    }


# A stored decision carries the confirmation inputs on the video row; the impact
# read needs no cast column because it evaluates the confirmation gate only.
_IMPACT_VIDEO_SELECT = (
    "SELECT scene_match_source, scene_match_external_id, performer_resolution "
    "FROM videos WHERE id = %s"
)

_MAX_IMPACT_ROWS = 10_000


def _impact_route(confirming_source: str | None) -> str:
    """Route + provider of a confirmation, reduced to a countable bucket."""
    if not confirming_source:
        return "none"
    route = str(confirming_source.split(":", 1)[0])
    if route == "scene_match":
        provider = _provider_key(str(confirming_source).split(":", 2)[1] if ":" in confirming_source else "")
        return f"scene_match:{provider}" if provider else "scene_match:trusted"
    return route


def _impact_window(hours: int | None) -> int | None:
    if hours is None:
        return None
    try:
        window = int(hours)
    except (TypeError, ValueError):
        raise ValueError("hours must be an integer number of hours") from None
    if not 1 <= window <= MAX_DRY_RUN_HOURS:
        raise ValueError(f"hours must be between 1 and {MAX_DRY_RUN_HOURS}")
    return window


def _impact_limit(limit: int) -> int:
    try:
        return max(1, min(_MAX_IMPACT_ROWS, int(limit)))
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer") from None


def _tally_identity_conflicts(report: dict[str, Any], conflicts: dict[str, int],
                              released: dict[str, int]) -> tuple[int, int]:
    """Fold one gate report into the probe's counters, returning (mirrors, truncated).

    Counts only: the conflict kind is the whole story, so no row identity and no
    name leaves here. A self-name mirror is tracked apart from the link releases
    because it is verdict-neutral - it explains nothing about the pair.
    """
    tally = report["aggregate"]
    for kind, count in tally["blocking"].items():
        conflicts[kind] += count
    mirrors = 0
    for kind, count in tally["explained"].items():
        if kind == KIND_ALIAS_SELF_NAME_MIRROR:
            # The alias said nothing the name collision had not already said.
            mirrors += count
        else:
            released[kind] += count
    return mirrors, int(bool(tally["truncated"]))


def independent_evidence_impact(
    conn: Any, *, hours: int | None = None, limit: int = _MAX_IMPACT_ROWS,
) -> dict[str, Any]:
    """What the evidence-v2 gate would confirm on stored decisions — aggregates only.

    Runs the legacy and the v2 confirmation gate side by side over the current
    video rows and reports counters and reason/route buckets only: no film ids,
    no names, no cast values leave this function. Rows whose performer identity
    the live gate rejects before confirmation (missing/unresolved or ambiguous
    alias) are counted separately and never attributed to either gate. Other
    hard gates (opt-in, gallery, promo, override) remain outside this probe and
    are measured by the dry-run twin. Everything it touches is a SELECT, so it
    is safe inside a READ ONLY transaction and writes nothing even when the
    operator runs it on the production catalog. ``hours`` and ``limit`` bound
    the cohort the same way the dry-run twin does.
    """
    window = _impact_window(hours)
    clamped = _impact_limit(limit)

    where = "WHERE d.level = 'auto' AND d.performer_id IS NOT NULL"
    params: list[Any] = []
    if window is not None:
        where += " AND d.created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)"
        params.append(window)
    rows = conn.execute(
        f"SELECT d.video_id, d.performer_id FROM video_face_decisions d {where} "
        "ORDER BY d.created_at DESC LIMIT %s",
        (*params, clamped),
    ).fetchall()

    legacy: dict[str, int] = {}
    v2: dict[str, int] = {}
    routes: dict[str, int] = {}
    newly_confirmed = still_confirmed = blocked_after_legacy = 0
    missing_video = unresolved_performer = ambiguous_alias = 0
    conflicts = dict.fromkeys(CONFLICT_KINDS, 0)
    released = dict.fromkeys(CONFLICT_KINDS, 0)
    mirrors = 0
    truncated_rows = 0
    for video_id, performer_id in rows:
        vrow = conn.execute(_IMPACT_VIDEO_SELECT, (str(video_id),)).fetchone()
        if vrow is None:
            missing_video += 1
            continue
        video_row = {"id": str(video_id), "scene_match_source": vrow[0],
                     "scene_match_external_id": vrow[1], "performer_resolution": vrow[2]}
        # The gate's own judgement, so the probe counts the same reasons the
        # writer acts on: reported whatever the link flag decides.
        report = _video_identity(conn, video_row, str(performer_id))
        alias_keys, perf_err = report["alias_keys"], report["err"]
        row_mirrors, row_truncated = _tally_identity_conflicts(report, conflicts, released)
        mirrors += row_mirrors
        truncated_rows += row_truncated
        if perf_err or not alias_keys:
            # The live gate refuses this identity before confirmation; count the
            # category, never attribute a confirmation to a blocked row.
            if perf_err == "ambiguous_performer_alias":
                ambiguous_alias += 1
            else:
                unresolved_performer += 1
            continue
        legacy_source, legacy_err = _find_independent_confirmation_legacy(
            conn, video_row, str(performer_id), alias_keys)
        v2_source, v2_err = _find_independent_confirmation_v2(
            conn, video_row, str(performer_id), alias_keys)
        legacy_key = "confirmed" if legacy_source else str(legacy_err or "abstained")
        v2_key = "confirmed" if v2_source else str(v2_err or "abstained")
        legacy[legacy_key] = legacy.get(legacy_key, 0) + 1
        v2[v2_key] = v2.get(v2_key, 0) + 1
        if v2_source:
            routes[_impact_route(v2_source)] = routes.get(_impact_route(v2_source), 0) + 1
            if legacy_source:
                still_confirmed += 1
            else:
                newly_confirmed += 1
        elif legacy_source:
            # The extension may only tighten abstention; a row legacy confirmed and
            # v2 refuses must be visible, not silently accepted.
            blocked_after_legacy += 1
    return {
        "evaluated": len(rows),
        "missing_video_rows": missing_video,
        "unresolved_performers": unresolved_performer,
        "ambiguous_performer_alias": ambiguous_alias,
        # Alias-conflict attribution (alias-fix-2512): which kind of conflict
        # still blocks and which one an operator-confirmed identity link
        # explained. Counted whatever the link flag decided, and always
        # aggregate-only - no row ids, no names.
        "identity_conflicts": conflicts,
        "identity_conflicts_released": released,
        "identity_conflicts_self_name_mirrors": mirrors,
        "identity_conflicts_truncated_rows": truncated_rows,
        "identity_link_evidence": bool(identity_link_evidence_enabled()),
        "identity_alias_scope": bool(bound_alias_scope_enabled()),
        "legacy": legacy,
        "v2": v2,
        "delta": {
            "confirmed_both": still_confirmed,
            "newly_confirmed": newly_confirmed,
            "tightened_to_abstain": blocked_after_legacy,
        },
        "v2_confirmation_routes": routes,
        "writes": False,
    }


def _gated_shadow_payload(conn: Any, *, job_id: str, mode: str,
                          shadow_payload: dict[str, Any],
                          run_token: str | None = None,
                          video_id: str | None = None) -> dict[str, Any]:
    """The payload the gates see, with the durable ledger under a write mode.

    Only ``auto`` is widened, because only ``auto`` can write: the temporal gate has to
    be answered from the moments this run actually left in ``video_face_evidence``, and
    not from the observations the run still holds in memory. A run whose evidence write
    was refused, or whose moments belong to an earlier attempt of the same job, reads
    back ``absent`` here and is blocked - which is the answer, since a reviewer of that
    film would otherwise be shown a cast nobody can prove.

    SHADOW is left alone on purpose. It counts what a write *would* have needed and keeps
    no crops at all, so demanding a durable ledger from it would turn every pilot verdict
    into ``evidence_moments_absent`` and measure nothing, and the stored-only replay of a
    past decision keeps its own read there. Under ``auto`` no caller-supplied ledger
    survives: the dict a caller hands is a claim, not a read, so it is replaced with what
    the row-holding table actually says (raport-finalrev B1) - otherwise a payload could
    carry a legacy or foreign ledger straight past the token and film binding below.

    A write mode is read under the token it names and nothing else (raport-revrc2-r4-2712
    B1): handed no token, an empty or a blank one, the ledger read is refused outright -
    not the newest attempt, and not the pre-0060 rows that name no run. Those rows are a
    reviewer's history of the film, which the display read still serves, and they are not
    proof of what this write measured. ``video_id`` binds the rows to the film being
    decided, so a token whose moments belong to another film certifies nothing here.
    """
    if mode != "auto":
        return shadow_payload
    from common.video_face_evidence import TOKEN_POLICY_REQUIRED, load_moment_ledger

    return {**shadow_payload,
            "evidence_ledger": bind_ledger_film(load_moment_ledger(
                conn, job_id, run_token=_decision_run_token(run_token),
                run_token_policy=TOKEN_POLICY_REQUIRED), video_id=video_id)}


def evaluate_and_apply_face_cast(
    conn: Any,
    *,
    job_id: str,
    video_id: str,
    summary: dict[str, Any],
    shadow_payload: dict[str, Any],
    job_mode: str | None = None,
    run_token: str | None = None,
) -> dict[str, Any]:
    """Run default-deny opt-in and multi-gate verification for one face-shadow decision.

    ``job_mode`` is the mode the job started in. It caps what this call may do, so a
    panel switch in the middle of a job cannot turn a measurement into a write.
    ``run_token`` attributes the evidence this gate is judged on to one attempt and is
    required for the attempt to be judged at all: a write with no token, a blank one, or
    one whose moments belong to another film or another run, is refused. The gates
    themselves live in :func:`evaluate_cast_qualification`, the single chain shared with
    the dry-run preview.
    """
    settings = load_face_cast_settings(conn)
    performer_id = str(summary.get("performer_id") or "").strip()
    level = str(summary.get("level") or "no_result")
    mode, refusal = refuse_before_gates(settings, job_mode, level=level,
                                        performer_id=performer_id)
    if refusal is not None:
        return refusal
    wanted_mode = settings["auto_mode_wanted"]
    model_version = str(shadow_payload.get("model_version") or "").strip() or None

    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"face-cast:{video_id}",))

    video_cur = conn.execute(
        "SELECT id, title, channel_name, performers, scene_match_source, "
        "scene_match_external_id, source_text, source_filename, performer_resolution "
        "FROM videos WHERE id = %s FOR UPDATE",
        (str(video_id),),
    )
    vrow = video_cur.fetchone()
    if vrow is None:
        return {"action": "noop", "outcome": "noop", "mode": mode, "reason": "unknown_video", "changed": False}
    video_row = dict(zip([col.name for col in video_cur.description], vrow))
    inputs = _gate_inputs(conn, job_id=job_id, video_id=str(video_id), video_row=video_row)
    current_cast = inputs["current_cast"]
    phash_fp, source_kind, run_id = inputs["phash_fp"], inputs["source_kind"], inputs["run_id"]
    batch_id = inputs["batch_id"]

    if mode == "off":
        return _block_result(
            conn,
            batch_id=batch_id,
            job_id=job_id,
            video_id=str(video_id),
            performer_id=performer_id,
            performer_name=performer_id,
            source_kind=source_kind,
            run_id=run_id,
            mode="auto" if wanted_mode == "auto" else "off",
            reason="kill_switch_off",
            cast_before=current_cast,
            phash_fp=phash_fp,
            model_version=model_version,
        )

    q = evaluate_cast_qualification(
        conn, video_row=video_row, job_id=job_id, summary=summary,
        shadow_payload=_gated_shadow_payload(conn, job_id=job_id, mode=mode,
                                             shadow_payload=shadow_payload,
                                             run_token=run_token,
                                             video_id=str(video_id)),
        inputs=inputs,
    )
    if mode == "auto":
        existing = _already_recorded_auto_apply(conn, job_id, q["performer_id"])
        if existing is not None:
            return existing

    if q["verdict"] == "not_auto":
        return _noop(mode, "decision_not_auto")
    if q["verdict"] == "blocked":
        return _block_result(
            conn,
            batch_id=q["batch_id"],
            job_id=job_id,
            video_id=str(video_id),
            performer_id=q["performer_id"],
            performer_name=q["display_name"],
            source_kind=q["source_kind"],
            run_id=q["run_id"],
            mode=mode,
            reason=q["reason"],
            cast_before=q["current_cast"],
            phash_fp=q["phash_fp"],
            model_version=q["model_version"],
            source_revision=q["src_rev"],
        )
    if q["verdict"] == "already_in_cast":
        return _record_already_in_cast(
            conn,
            mode=mode,
            batch_id=q["batch_id"],
            job_id=job_id,
            video_id=str(video_id),
            performer_id=q["performer_id"],
            performer_name=q["display_name"],
            source_kind=q["source_kind"],
            run_id=q["run_id"],
            current_cast=q["current_cast"],
            src_rev=q["src_rev"],
            phash_fp=q["phash_fp"],
            model_version=q["model_version"],
        )

    return _write_or_simulate_cast(
        conn,
        mode=mode,
        batch_id=q["batch_id"],
        job_id=job_id,
        video_id=str(video_id),
        performer_id=q["performer_id"],
        display_name=q["display_name"],
        alias_keys=q["alias_keys"],
        channel_name=video_row.get("channel_name"),
        source_kind=q["source_kind"],
        run_id=q["run_id"],
        current_cast=q["current_cast"],
        confirming_source=q["confirming_source"],
        src_rev=q["src_rev"],
        phash_fp=q["phash_fp"],
        model_version=q["model_version"],
    )


def _alias_keys_for(conn: Any, performer_id: str, added_names: list[str]) -> set[str]:
    canonical, alias_keys, _err = _resolve_performer(conn, performer_id)
    keys = set(alias_keys or set())
    for name in [canonical, performer_id, *added_names]:
        if name:
            keys.add(flatten_name(name))
    return keys


def _proposal_payload_names(payload: Any, performer_id: str, alias_keys: set[str]) -> bool:
    payload = _json_val(payload, {})
    if str(payload.get("performer_id") or "") == str(performer_id):
        return True
    if any(flatten_name(payload.get(key)) in alias_keys
           for key in ("performer_name", "candidate", "normalized")):
        return True
    return any(_names_match_aliases(payload.get(key), alias_keys)
               for key in ("performer_names", "candidate_cast"))


def _human_confirmed_after(
    conn: Any,
    decision_id: int,
    video_id: str,
    performer_id: str,
    added_names: list[str],
) -> bool:
    """Did a person confirm this performer after the automatic write?

    The approval can live in the legacy cast queue, the shared proposal queue or
    an accepted metadata review, and it can name the performer by id or by name,
    so every queue is checked by both.
    """
    row = conn.execute(
        "SELECT 1 FROM face_cast_decisions_audit WHERE decision_id = %s",
        (decision_id,),
    ).fetchone()
    if row is None:
        return False
    applied = "(SELECT created_at FROM face_cast_decisions_audit WHERE decision_id = %s)"
    alias_keys = _alias_keys_for(conn, performer_id, added_names)

    if conn.execute(
        "SELECT 1 FROM video_cast_proposals "
        f"WHERE video_id = %s AND status = 'approved' AND decided_at > {applied} "
        "AND ((performer_id IS NOT NULL AND performer_id = %s)"
        "     OR lower(performer_name) = ANY (%s)) "
        "LIMIT 1",
        (video_id, decision_id, performer_id, sorted(alias_keys)),
    ).fetchone() is not None:
        return True

    for _payload, in conn.execute(
        "SELECT payload FROM video_proposals "
        f"WHERE video_id = %s AND status = 'approved' AND decided_at > {applied}",
        (video_id, decision_id),
    ).fetchall():
        if _proposal_payload_names(_payload, performer_id, alias_keys):
            return True

    for (changes,) in conn.execute(
        "SELECT changes FROM metadata_review_proposals "
        f"WHERE video_id = %s AND status = 'accepted' AND reviewed_at > {applied}",
        (video_id, decision_id),
    ).fetchall():
        if _names_match_aliases(_extract_review_performers(changes), alias_keys):
            return True
    return False


def _check_undo_conflict(
    conn: Any,
    *,
    decision_id: int,
    video_id: str,
    performer_id: str,
    current_cast: list[str],
    expected_after: list[str],
    added_names: list[str],
) -> str | None:
    if _has_manual_override(conn, video_id):
        return "manual_override_present"
    if _human_confirmed_after(conn, int(decision_id), video_id, performer_id, added_names):
        return "human_confirmed_after_apply"
    if [flatten_name(x) for x in current_cast] != [flatten_name(x) for x in expected_after]:
        return "cast_modified_since_apply"
    added_keys = {flatten_name(x) for x in added_names}
    if not added_keys or not any(flatten_name(x) in added_keys for x in current_cast):
        return "added_name_not_present"
    return None


def revert_face_cast_decision(
    conn: Any,
    decision_id: int,
    *,
    actor: str = "admin",
    reason: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely revert one auto-applied face cast addition if unchanged since apply."""
    row = conn.execute(
        "SELECT decision_id, video_id, performer_id, performer_name, outcome, "
        "cast_before, cast_after, added_names, created_at, reverted_at "
        "FROM face_cast_decisions_audit WHERE decision_id = %s"
        + ("" if dry_run else " FOR UPDATE"),
        (int(decision_id),),
    ).fetchone()
    if row is None:
        return {"changed": False, "status": "not_found", "decision_id": int(decision_id)}
    video_id = str(row[1])
    performer_id = str(row[2])
    outcome = str(row[4])
    if outcome == "reverted" or row[9] is not None:
        return {"changed": False, "status": "already_reverted", "decision_id": int(decision_id)}
    if outcome != "applied":
        return {
            "changed": False,
            "status": "not_applied",
            "outcome": outcome,
            "decision_id": int(decision_id),
        }

    if not dry_run:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"face-cast:{video_id}",))

    vrow = conn.execute(
        "SELECT performers FROM videos WHERE id = %s" + ("" if dry_run else " FOR UPDATE"),
        (video_id,),
    ).fetchone()
    if vrow is None:
        return {"changed": False, "status": "video_missing", "decision_id": int(decision_id)}

    current_cast = cast_names(vrow[0])
    expected_after = [str(x) for x in (_json_val(row[6], []) or [])]
    added_names = [str(x) for x in (_json_val(row[7], []) or [])]
    conflict = _check_undo_conflict(
        conn,
        decision_id=int(decision_id),
        video_id=video_id,
        performer_id=performer_id,
        current_cast=current_cast,
        expected_after=expected_after,
        added_names=added_names,
    )
    if conflict is not None:
        if not dry_run:
            # `outcome` stays `applied`: the write happened and a person can
            # still see it. The refusal carries its own note, so the history is
            # append-only in meaning even without a new column.
            conn.execute(
                "UPDATE face_cast_decisions_audit SET "
                "revert_note = %s, reverted_by = %s "
                "WHERE decision_id = %s AND outcome = 'applied'",
                (f"revert_conflict:{conflict}", str(actor)[:120] or "admin", int(decision_id)),
            )
        return {
            "changed": False,
            "status": "conflict",
            "reason": conflict,
            "decision_id": int(decision_id),
            "video_id": video_id,
        }

    added_keys = {flatten_name(x) for x in added_names}
    restored_cast = [name for name in current_cast if flatten_name(name) not in added_keys]
    if dry_run:
        return {
            "changed": False,
            "status": "would_revert",
            "decision_id": int(decision_id),
            "video_id": video_id,
            "removed_names": added_names,
            "restored_cast": restored_cast,
        }

    conn.execute(
        "UPDATE videos SET performers = %s::jsonb WHERE id = %s",
        (json.dumps(restored_cast, ensure_ascii=False), video_id),
    )
    conn.execute(
        "UPDATE face_cast_decisions_audit SET outcome = 'reverted', "
        "reverted_at = CURRENT_TIMESTAMP, reverted_by = %s, revert_note = %s "
        "WHERE decision_id = %s",
        (str(actor)[:120] or "admin", str(reason or "manual_revert")[:500], int(decision_id)),
    )
    return {
        "changed": True,
        "status": "reverted",
        "decision_id": int(decision_id),
        "video_id": video_id,
        "removed_names": added_names,
        "restored_cast": restored_cast,
    }


def revert_face_cast_batch(
    conn: Any,
    batch_id: str,
    *,
    actor: str = "admin",
    reason: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Revert all auto-applied decisions for ``batch_id`` in reverse chronological order."""
    rows = conn.execute(
        "SELECT decision_id FROM face_cast_decisions_audit "
        "WHERE batch_id = %s AND outcome = 'applied' AND reverted_at IS NULL "
        "ORDER BY decision_id DESC",
        (str(batch_id),),
    ).fetchall()
    items = [
        revert_face_cast_decision(
            conn, int(decision_id), actor=actor, reason=reason, dry_run=dry_run,
        )
        for (decision_id,) in rows
    ]
    return {
        "batch_id": str(batch_id),
        "dry_run": bool(dry_run),
        "total": len(items),
        "reverted": sum(1 for i in items if i["status"] in {"reverted", "would_revert"}),
        "conflicts": sum(1 for i in items if i["status"] == "conflict"),
        "items": items,
    }


def describe_cast_batch(conn: Any, batch_id: str) -> dict[str, Any]:
    """Read-only accounting for the one batch ``batch_id`` names.

    A caller that runs unattended has to distinguish "this batch has nothing to
    undo" from "this identifier names no batch at all", because neither may be
    answered by widening the selection. ``known`` is false only when no audit row
    carries the identifier; ``revertible`` counts the applied rows a revert would
    still take back, ``reverted`` the ones a previous run already took back.
    """
    rows = conn.execute(
        "SELECT outcome, decided_by, "
        "COUNT(*) FILTER (WHERE reverted_at IS NULL) AS pending, "
        "COUNT(*) FILTER (WHERE reverted_at IS NOT NULL) AS reverted "
        "FROM face_cast_decisions_audit WHERE batch_id = %s "
        "GROUP BY outcome, decided_by",
        (str(batch_id),),
    ).fetchall()
    outcomes: dict[str, int] = {}
    writers: set[str] = set()
    pending = reverted = 0
    for row in rows:
        outcome, decided_by = str(row[0]), str(row[1] or "")
        open_count, undone_count = int(row[2]), int(row[3])
        outcomes[outcome] = outcomes.get(outcome, 0) + open_count + undone_count
        writers.add(decided_by)
        if outcome == "applied":
            pending += open_count
            reverted += undone_count
        elif outcome == "reverted":
            # The undo path flips ``outcome`` as it stamps ``reverted_at``, so a batch that
            # was already taken back only appears under "reverted". Counting it here is what
            # lets ``--revert-batch`` say "already reverted" instead of the false "this batch
            # applied no cast rows" in an unattended close-out report.
            reverted += open_count + undone_count
    return {
        "batch_id": str(batch_id),
        "known": bool(rows),
        "rows": sum(outcomes.values()),
        "revertible": pending,
        "reverted": reverted,
        "outcomes": outcomes,
        "decided_by": sorted(writers),
    }
