"""Aggregate cause diagnostics that stand beside the face-cast gate chain.

The gate answers one question - *may this film be written* - and it answers it by
short-circuit (``face_cast_auto._collect_block_reason`` is an ``or`` chain). With
``auto_mode=off`` the answer is ``mode_off`` for every decision and the chain reports
nothing else, which is exactly right for a writer and useless for an operator who has to
say *why* nothing is being cast and *what would still block it* once the mode is opened.
This module answers that second question without touching the first one:

* the real verdict is **reused, never re-derived** - :func:`cohort_cause_diagnostics`
  calls the supported dry-run (``face_cast_auto.dry_run_recent_qualifications``) and
  copies its aggregates, so ``auto_mode=off`` still reads ``mode_off`` for every row;
* the cause walk runs the **existing predicates** (``performer_identity_conflicts``, the
  temporal, gallery, content and human-will checks) per decision *outside* the chain, so
  co-occurring gaps become visible instead of hiding behind the first refusal;
* the walk is **checked against the chain** rather than trusted: the earliest cause it
  finds must be the very stage the chain stopped at, and any divergence is counted in
  ``consistency`` instead of being quietly averaged away;
* it **decides nothing** and creates nothing: no consent, no identity link, no flag, no
  mode change, no audit row.

Output is counts only: every bucket carries ``decisions`` and distinct ``films``, and no
film id, job id, performer name, alias text, cast value, token or verification note is
ever returned, so a report can be pasted into an incident thread without disclosing a
person. The read is bounded twice over - by the cohort clamp and by a statement budget -
and a walk that stopped early says so under ``truncated`` rather than passing a partial
cohort off as the whole one.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from common import face_cast_auto as auto
from common import face_only_analysis as face_only
from common import performer_identity_conflicts as identity
from common import performer_identity_links as link_store

#: Shape marker, so a stored report can never be mistaken for a later one.
REPORT_SCHEMA = "face-cast-causes/1"

#: Cohort clamp: deliberately the number the supported dry-run already clamps to
#: (``max(1, min(200, limit))``), so an operator learns one limit rather than two.
MAX_CAUSE_DECISIONS = 200
#: Statement budget for the walk - a hard ceiling, and the default a run starts with.
#: A walked row costs a couple of dozen reads counting the chain it re-runs, so 4 000
#: bounds a full 200-row cohort and a smaller budget narrows the cohort instead of lying.
MAX_QUERY_BUDGET = 8000
DEFAULT_QUERY_BUDGET = 4000

#: The chain's own precedence up to the consent gate. A reason missing from this list
#: means the chain walked past all four of these stages, so the walk must not have
#: found a cause there - which is what makes ``consistency`` a real assertion.
EARLY_GATE_ORDER = (
    "phash_job_not_done", "phash_revision_mismatch",
    "ambiguous_performer_alias", "performer_inactive_or_missing", "performer_name_missing",
    "insufficient_support", "insufficient_temporal_gap", "evidence_moments_absent",
    "evidence_run_unattributed", "evidence_film_mismatch",
    "performer_not_opted_in", "material_not_opted_in", "source_not_opted_in",
    "source_requires_existing_cast",
)

#: A blocking hit whose text a person claimed, versus one a synchronizer copied.
#: ``alias_self_name_mirror`` is in neither set on purpose: it explains nothing alone.
COLLISION_KINDS = (
    identity.KIND_NAME, identity.KIND_ALIAS_EXACT, identity.KIND_CONTRADICTION,
    identity.KIND_TRUNCATED,
)
OVERLAP_KINDS = (identity.KIND_ALIAS_NORMALIZED_ONLY, identity.KIND_ALIAS_UNBOUND)

#: How long a confirmation has stood unchallenged. ``.40`` has no expiry column and no
#: recheck loop (``eligibility50`` E5), so this census is the only honest age signal.
PROOF_AGE_BUCKETS = (("under_30d", 0, 30), ("30_to_90d", 30, 90),
                     ("90_to_365d", 90, 365), ("over_365d", 365, None))

_CONSENT_SELECT = "opt_in_enabled, adult_verified, revoked_at, verified_by, verified_at"
_MATERIAL_SELECT = f"{_CONSENT_SELECT}, allow_without_existing_cast"

#: Enough of the film row to run the content gate and derive the channel keys. The
#: current cast always comes from the chain's own gate inputs, never from a second read.
_VIDEO_SELECT = (
    "SELECT id, title, channel_name, performers, scene_match_source, scene_match_external_id, "
    "source_text, source_filename FROM videos WHERE id = %s"
)

_COHORT_SELECT = (
    "SELECT d.job_id, d.video_id, d.model_version, d.level, d.performer_id, d.support, "
    "d.run_token FROM video_face_decisions d {join} {where} "
    "ORDER BY d.created_at DESC LIMIT %s"
)

_WINDOW_CENSUS = (
    "SELECT count(*), count(DISTINCT d.video_id) FROM video_face_decisions d {join} {where}"
)


class _Tally:
    """Decisions and distinct films per cause code - the whole memory of a bucket."""

    def __init__(self) -> None:
        self._decisions: dict[str, int] = {}
        self._films: dict[str, set[int]] = {}

    def add(self, code: str, film_key: int) -> None:
        if not code:
            return
        self._decisions[code] = self._decisions.get(code, 0) + 1
        self._films.setdefault(code, set()).add(film_key)

    def distinct_films(self) -> int:
        return len({key for bucket in self._films.values() for key in bucket})

    def as_dict(self) -> dict[str, dict[str, int]]:
        return {code: {"decisions": count, "films": len(self._films[code])}
                for code, count in sorted(self._decisions.items(),
                                          key=lambda kv: (-kv[1], kv[0]))}


class _Budget:
    """Counts the diagnostic's own reads, so cohort cost is a stated number and not a hope.

    Approximate by design: one unit per grouped read, not one per statement the gate
    helpers send internally. The exact statement total is the caller's job - the CLI
    reports it from its read-only guard - because only the connection knows it.
    """

    def __init__(self, limit: int) -> None:
        self.limit = int(limit)
        self.used = 0

    def spend(self, cost: int = 1) -> bool:
        self.used += cost
        return self.used <= self.limit

    @property
    def exhausted(self) -> bool:
        return self.used > self.limit


def _gate_stage(reason: Any) -> int:
    """Where a reason sits in the chain: its own stage, or past all early gates."""
    key = str(reason or "")
    return EARLY_GATE_ORDER.index(key) if key in EARLY_GATE_ORDER else len(EARLY_GATE_ORDER)


def _earliest(stages: list[Any]) -> Any:
    """The stage a non-short-circuiting walk would have stopped at."""
    known = [_gate_stage(value) for value in stages if value]
    return min(known) if known else None


# ---------------------------------------------------------------------------
# consent: the gate's own rows, read finer than the gate folds them
# ---------------------------------------------------------------------------

def _subject_gaps(kind: str, row: Any) -> tuple[bool, list[str]]:
    """``(blocks, codes)`` for one consent subject row.

    ``blocks`` reproduces the gate's condition exactly - a subject counts only with
    ``opt_in_enabled and adult_verified and revoked_at IS NULL`` - so the diagnostic
    cannot disagree with the writer about whether consent exists. The codes then split
    the single refusal the gate returns into the four things an operator has to tell
    apart: no row at all, a row that says no, a withdrawn row, a row that never proved age.
    """
    if row is None:
        return True, [f"consent_{kind}_absent"]
    enabled, adult, revoked = bool(row[0]), bool(row[1]), row[2] is not None
    codes: list[str] = []
    if enabled and not adult:
        codes.append(f"consent_{kind}_invariant_age_unconfirmed")
    if enabled and revoked:
        codes.append(f"consent_{kind}_invariant_revoked")
    if adult and not (str(row[3] or "").strip() and row[4] is not None):
        codes.append(f"consent_{kind}_proof_metadata_absent")
    if not enabled:
        return True, codes + [f"consent_{kind}_disabled"]
    if revoked:
        return True, codes + [f"consent_{kind}_revoked"]
    if not adult:
        return True, codes + [f"consent_{kind}_age_unconfirmed"]
    return False, codes


def _channel_gaps(keys: list[str], rows: list[tuple]) -> tuple[bool, list[str]]:
    """Whether the film's channel grants stand, and which gap says that they do not."""
    if not keys:
        # Nothing to ask about: unavailable data, not a refusal.
        return False, ["consent_channel_keys_unavailable"]
    if not rows:
        return True, ["consent_channel_absent"]
    revoked = [row for row in rows if row[2] is not None]
    active = [row for row in rows if bool(row[0]) and bool(row[1]) and row[2] is None]
    codes = ["consent_channel_revoked"] if revoked else []
    if not active:
        codes.append("consent_channel_unproven")
    return bool(not active or revoked), codes


def _present(kind: str, value: Any, tally: _Tally, film_key: int) -> None:
    """Whether the consent row exists at all - a different fact from what it says."""
    tally.add(f"consent_{kind}_row_{'present' if value else 'absent'}", film_key)


def _consent_subjects(conn: Any, *, performer_id: str, video_id: str,
                      keys: list[str]) -> tuple[Any, Any, list[Any]]:
    """The gate's own three consent reads, minus the lock the gate adds."""
    perf = conn.execute(
        f"SELECT {_CONSENT_SELECT} FROM face_cast_eligible_performers WHERE performer_id = %s",
        (str(performer_id),)).fetchone()
    mat = conn.execute(
        f"SELECT {_MATERIAL_SELECT} FROM face_cast_eligible_sources WHERE source_key = %s",
        (f"video:{video_id}",)).fetchone()
    chan_rows = conn.execute(
        f"SELECT {_MATERIAL_SELECT} FROM face_cast_eligible_sources WHERE source_key = ANY(%s)",
        (keys,)).fetchall() if keys else []
    return perf, mat, list(chan_rows)


def _first_cast_gap(mat: Any, chan_rows: list[Any], existing_cast: list[str],
                    tally: _Tally, film_key: int) -> str | None:
    """Whether a film's first name has its own grant, and which subject withheld it.

    Only the gate's order says which of the two source rows a first cast is missing, so the
    fact and the subject are both counted: an operator has to know whether the material or the
    channel is the one that never allowed it.
    """
    if existing_cast:
        return None
    tally.add("consent_first_cast_gate_applies", film_key)
    active = [row for row in chan_rows if bool(row[0]) and bool(row[1]) and row[2] is None]
    if not bool(mat[5]):
        tally.add("consent_first_cast_not_allowed_material", film_key)
        return "source_requires_existing_cast"
    if active and not any(bool(row[5]) for row in active):
        tally.add("consent_first_cast_not_allowed_channel", film_key)
        return "source_requires_existing_cast"
    return None


def _tally_subject(kind: str, row: Any, tally: _Tally, film_key: int) -> bool:
    """One consent subject: every split it states, and whether it refuses the cast."""
    blocked, codes = _subject_gaps(kind, row)
    _present(kind, row, tally, film_key)
    for code in codes:
        tally.add(code, film_key)
    return blocked


def _tally_channels(keys: list[str], rows: list[Any], tally: _Tally, film_key: int) -> bool:
    """The channel subject, whose several rows are one question: does the source allow it."""
    blocked, codes = _channel_gaps(keys, rows)
    _present("channel", rows, tally, film_key)
    for code in codes:
        tally.add(code, film_key)
    return blocked


def _read_consent(conn: Any, *, performer_id: str, video_id: str, channel_name: Any,
                  existing_cast: list[str], budget: _Budget, tally: _Tally,
                  film_key: int) -> str | None:
    """The gate-equivalent consent reason, plus the diagnostic split behind it.

    Same tables, columns and truth table as ``_check_opt_in_eligibility``, read without
    ``FOR SHARE`` because this is a preview: the writer keeps the lock that makes a
    concurrent revocation wait for it, and ``data_availability.consent_locks_held``
    records that this read deliberately held none.

    The gate returns at its first refusal; the walk does not, because the question this module
    exists to answer is what *else* is wrong with the film. Every subject is still tallied and
    the earliest refusal is the one returned, so the co-occurring count grows while the
    first-refusal count stays the gate's own.
    """
    if not budget.spend(3):
        return None
    keys = auto._candidate_channel_keys(str(video_id), channel_name)
    perf, mat, chan_rows = _consent_subjects(conn, performer_id=performer_id,
                                             video_id=video_id, keys=keys)
    reasons: list[str] = []
    if _tally_subject("performer", perf, tally, film_key):
        reasons.append("performer_not_opted_in")
    if _tally_subject("material", mat, tally, film_key):
        reasons.append("material_not_opted_in")
    if _tally_channels(keys, chan_rows, tally, film_key):
        reasons.append("source_not_opted_in")
    if mat is not None:
        # A film whose material row is missing cannot be asked whether its first name is
        # allowed: the absent row above is the honest finding, not a second judgement.
        gap = _first_cast_gap(mat, chan_rows, existing_cast, tally, film_key)
        if gap:
            reasons.append(gap)
    if reasons:
        return reasons[0]
    tally.add("consent_granted", film_key)
    return None


# ---------------------------------------------------------------------------
# identity: a collision a person claimed, versus a string a synchronizer copied
# ---------------------------------------------------------------------------

def _attribute_identity(report: dict[str, Any], tally: _Tally, film_key: int) -> None:
    """Fold one identity report into collision, overlap and absent-proof buckets.

    The report is the gate's own (:func:`performer_identity_conflicts.evaluate_identity_conflicts`),
    so this only classifies hits the gate already found - it cannot add or remove a block.
    """
    aggregate = report.get("aggregate") or {}
    blocking = aggregate.get("blocking") or {}
    explained = aggregate.get("explained") or {}
    for kind in sorted(blocking):
        group = ("collision" if kind in COLLISION_KINDS
                 else "overlap" if kind in OVERLAP_KINDS else "neutral")
        tally.add(f"identity_{group}_{kind}", film_key)
    for kind in sorted(explained):
        tally.add(f"identity_explained_{kind}", film_key)
    if blocking:
        tally.add("identity_blocking", film_key)
    elif explained:
        # An overlap that exists and is accounted for: not a block, and not a clean row.
        tally.add("identity_explained_only", film_key)
    else:
        # The absence of a collision is a measured fact here, not an empty bucket, so a
        # cohort of clean rows reads differently from a cohort that was never examined.
        tally.add("identity_clear", film_key)
    if (blocking or explained) and not aggregate.get("links_consulted"):
        # Something needed explaining and no confirmation could do it: with the relief
        # flags off the link table is not even read, and with them on an empty table
        # proves the very same absence.
        tally.add("identity_confirmation_absent", film_key)
    if aggregate.get("truncated"):
        tally.add("identity_hit_set_truncated", film_key)


# ---------------------------------------------------------------------------
# the cohort walk
# ---------------------------------------------------------------------------

def _cohort_where(hours: int | None, source: str | None) -> tuple[str, list[Any]]:
    """The supported dry-run's own selection, so both reads describe one cohort."""
    where = "WHERE d.level = 'auto' AND d.performer_id IS NOT NULL"
    params: list[Any] = []
    if hours is not None:
        where += " AND d.created_at >= CURRENT_TIMESTAMP - make_interval(hours => %s)"
        params.append(hours)
    if source and source != "all":
        where += " AND j.source_kind = %s"
        params.append(str(source))
    return where, params


def _walk_cohort(conn: Any, *, window: int | None, source: str | None,
                 clamped: int) -> list[tuple]:
    where, params = _cohort_where(window, source)
    sql = _COHORT_SELECT.format(join=auto.PHASH_JOB_OF_DECISION, where=where)
    return conn.execute(sql, (face_only.FACE_ONLY_SOURCE,
                              list(face_only.LIVE_PHASH_KINDS), *params, clamped)).fetchall()


def _window_census(conn: Any, *, window: int | None, source: str | None) -> dict[str, int]:
    """How big the cohort really is, which is what makes a clamp visible."""
    where, params = _cohort_where(window, source)
    sql = _WINDOW_CENSUS.format(join=auto.PHASH_JOB_OF_DECISION, where=where)
    row = conn.execute(sql, (face_only.FACE_ONLY_SOURCE,
                             list(face_only.LIVE_PHASH_KINDS), *params)).fetchone()
    return {"decisions": int(row[0] or 0), "films": int(row[1] or 0)}


def _walk_row(conn: Any, row: tuple, *, budget: _Budget, identity_memo: dict[str, dict[str, Any]],
              gallery_memo: dict[tuple[str, str], str | None],
              films: dict[str, int], memoizable: bool, first: _Tally, causes: _Tally,
              stats: dict[str, int]) -> None:
    """Every gate one stored decision would meet, counted without short-circuit."""
    job_id, video_id, model_version, level, performer_id, support, token = (
        str(row[0]), str(row[1]), row[2], str(row[3]), str(row[4]), row[5], row[6])
    if not budget.spend(2):
        return
    vrow = conn.execute(_VIDEO_SELECT, (video_id,)).fetchone()
    if vrow is None:
        # The decision names a film this database does not hold: nothing can be said
        # about its causes, and that is an availability finding, not a refusal.
        stats["rows_without_video"] = stats.get("rows_without_video", 0) + 1
        return
    film_key = films.setdefault(video_id, len(films) + 1)
    stats["walked"] = stats.get("walked", 0) + 1
    video_row = {"id": video_id, "title": vrow[1], "channel_name": vrow[2], "performers": vrow[3],
                 "scene_match_source": vrow[4], "scene_match_external_id": vrow[5],
                 "source_text": vrow[6], "source_filename": vrow[7]}
    summary = {"level": level or "no_result", "performer_id": performer_id,
               "support": int(support or 0)}
    shadow = auto.evidence_replay(conn, job_id, model_version, run_token=token, video_id=video_id)
    budget.spend(4)

    # The chain's first refusal, taken from the chain itself: the walk never invents one.
    chain = auto.evaluate_cast_qualification(
        conn, video_row=video_row, job_id=job_id, summary=summary, shadow_payload=shadow,
        lock=False)
    chain_reason = chain.get("reason")
    first.add(str(chain_reason or "would_apply"), film_key)
    budget.spend(3)

    if memoizable and performer_id in identity_memo:
        report = identity_memo[performer_id]
    else:
        report = auto._video_identity(conn, video_row, performer_id)
        if memoizable:
            identity_memo[performer_id] = report
    budget.spend(4)
    _attribute_identity(report, causes, film_key)
    temporal = auto._check_temporal_support(summary, shadow)
    causes.add(f"temporal_{temporal or 'supported'}", film_key)
    _gallery_verdict(conn, performer_id, str(shadow.get("model_version") or "").strip() or None,
                     memo=gallery_memo, budget=budget, tally=causes, film_key=film_key)
    consent = _read_consent(conn, performer_id=performer_id, video_id=video_id,
                            channel_name=vrow[2], existing_cast=chain["current_cast"],
                            budget=budget, tally=causes, film_key=film_key)
    _tally_consistency(chain_reason, [chain.get("job_err"), report.get("err"), temporal, consent],
                       stats)
    _walk_late_gates(conn, video_row=video_row, performer_id=performer_id,
                     alias_keys=report["alias_keys"], chain=chain, level=level,
                     performer_present=bool(performer_id), budget=budget, tally=causes,
                     film_key=film_key)


def _gallery_verdict(conn: Any, performer_id: str, model_version: str | None, *,
                     memo: dict[tuple[str, str], str | None], budget: _Budget,
                     tally: _Tally, film_key: int) -> None:
    """Gallery and lookalike freshness, once per (performer, model) inside one snapshot.

    ``audit_freshness`` is a global read, so re-running it per decision would multiply a
    whole-catalogue count by the cohort size for an answer that cannot move inside one
    read-only transaction. Memoizing it is a cost bound, not a different judgement.
    """
    if not budget.spend(1):
        tally.add("gallery_unread", film_key)
        return
    key = (str(performer_id), str(model_version or ""))
    if key not in memo:
        memo[key] = auto._check_gallery_and_audit(conn, performer_id, model_version)
    verdict = memo[key]
    # ``_check_gallery_and_audit`` already names gallery findings with the family prefix, so
    # the code is the verdict with that prefix folded away: one ``gallery_``, never two.
    tally.add(f"gallery_{(verdict or 'ready').removeprefix('gallery_')}", film_key)


def _tally_consistency(chain_reason: Any, stages: list[Any], stats: dict[str, int]) -> None:
    """Assert the walk stops where the chain stopped, or say which one disagrees.

    The chain short-circuits, so an earlier stage can hide every later one. The walk sees
    all of them, and its *earliest* must still be the stage the chain named - otherwise
    the diagnostic has drifted away from the gate it claims to explain.
    """
    stats["checked"] = stats.get("checked", 0) + 1
    expected = _earliest(stages)
    chain_stage = _gate_stage(chain_reason)
    if expected is None:
        if chain_stage < len(EARLY_GATE_ORDER):
            stats["missed_by_walk"] = stats.get("missed_by_walk", 0) + 1
        else:
            stats["agreed"] = stats.get("agreed", 0) + 1
        return
    if expected == chain_stage:
        stats["agreed"] = stats.get("agreed", 0) + 1
    else:
        stats["diverged"] = stats.get("diverged", 0) + 1


def _walk_late_gates(conn: Any, *, video_row: dict[str, Any], performer_id: str,
                     alias_keys: set[str], chain: dict[str, Any], level: str,
                     performer_present: bool, budget: _Budget, tally: _Tally,
                     film_key: int) -> None:
    """The gates that outlive a mode switch: fingerprint, content, and a human's veto."""
    video_id = str(video_row["id"])
    tally.add(f"job_{chain.get('job_err') or 'ok'}", film_key)
    if not chain.get("phash_fp"):
        tally.add("job_fingerprint_absent", film_key)
    combined = " ".join(str(video_row.get(key) or "")
                        for key in ("title", "source_text", "source_filename"))
    tally.add("content_promo_or_compilation" if auto._PROMO_OR_COMPILATION_RE.search(combined)
              else "content_plain", film_key)
    if level != "auto" or not performer_present:
        tally.add("decision_not_auto", film_key)
        return
    if not budget.spend(5):
        return
    if auto._has_manual_override(conn, video_id):
        tally.add("manual_override_present", film_key)
    if auto._has_rejected_claim(conn, video_id, performer_id, alias_keys):
        tally.add("rejected_or_skipped_claim", film_key)
    current_cast = chain["current_cast"]
    if auto._in_current_cast(current_cast, alias_keys):
        tally.add("already_in_cast", film_key)
    elif not current_cast:
        tally.add("cast_empty", film_key)
    else:
        tally.add("cast_nonempty_candidate_absent", film_key)


# ---------------------------------------------------------------------------
# census: how much proof exists anywhere, not only inside this cohort
# ---------------------------------------------------------------------------

def _proof_age_bucket(verified_at: Any, now: datetime) -> str:
    if verified_at is None:
        return "absent"
    if isinstance(verified_at, (int, float)) and not isinstance(verified_at, bool):
        # The shared connection facade hands every timestamp column back as epoch seconds,
        # so a bucket that only understood datetime objects would read a real proof as none.
        stamp = datetime.fromtimestamp(float(verified_at), tz=timezone.utc)
    else:
        stamp = verified_at if verified_at.tzinfo else verified_at.replace(tzinfo=timezone.utc)
    days = max(0, int((now - stamp).total_seconds() // 86_400))
    for name, low, high in PROOF_AGE_BUCKETS:
        if days >= low and (high is None or days < high):
            return name
    return "over_365d"


_REGISTRY_NAMES = ("rows", "opt_in_enabled", "age_confirmed", "revoked",
                   "opt_in_without_age_proof", "opt_in_while_revoked", "proof_metadata_missing")


def _consent_registry(conn: Any) -> dict[str, Any]:
    """One aggregate read per consent table: *does any documented proof exist at all*."""
    performer = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE opt_in_enabled), "
        "count(*) FILTER (WHERE adult_verified), count(*) FILTER (WHERE revoked_at IS NOT NULL), "
        "count(*) FILTER (WHERE opt_in_enabled AND NOT adult_verified), "
        "count(*) FILTER (WHERE opt_in_enabled AND revoked_at IS NOT NULL), "
        "count(*) FILTER (WHERE adult_verified AND (verified_by IS NULL OR verified_at IS NULL)) "
        "FROM face_cast_eligible_performers").fetchone()
    source = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE opt_in_enabled), "
        "count(*) FILTER (WHERE adult_verified), count(*) FILTER (WHERE revoked_at IS NOT NULL), "
        "count(*) FILTER (WHERE opt_in_enabled AND NOT adult_verified), "
        "count(*) FILTER (WHERE opt_in_enabled AND revoked_at IS NOT NULL), "
        "count(*) FILTER (WHERE adult_verified AND (verified_by IS NULL OR verified_at IS NULL)), "
        "min(verified_at), max(verified_at) FROM face_cast_eligible_sources").fetchone()
    now = datetime.now(timezone.utc)
    out = {f"performer_{name}": int(value or 0) for name, value in zip(_REGISTRY_NAMES, performer)}
    out.update({f"source_{name}": int(value or 0)
                for name, value in zip(_REGISTRY_NAMES, source[:7])})
    out["source_oldest_proof"] = _proof_age_bucket(source[7], now)
    out["source_newest_proof"] = _proof_age_bucket(source[8], now)
    return out


def _registry_census(conn: Any) -> dict[str, Any]:
    """Counts of the durable proof a decision would have to stand on."""
    census = {f"identity_links_{key.replace('|', '_')}": value
              for key, value in link_store.link_counters(conn).items()}
    census.update(_consent_registry(conn))
    census["decisions_audit_rows"] = int(
        conn.execute("SELECT count(*) FROM face_cast_decisions_audit").fetchone()[0] or 0)
    census["rejection_counter_rows"] = int(
        conn.execute("SELECT count(*) FROM face_cast_rejection_counters").fetchone()[0] or 0)
    return census


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def _clamp(value: Any, ceiling: int, name: str) -> int:
    try:
        return max(1, min(ceiling, int(value)))
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None


def cohort_cause_diagnostics(
    conn: Any, *, limit: int = 100, hours: int | None = 72, source: str | None = "all",
    max_queries: int = DEFAULT_QUERY_BUDGET, walk: bool = True,
) -> dict[str, Any]:
    """The real dry-run result, plus every cause the cohort shares behind it. Counts only.

    ``hours`` and ``source`` are validated by the supported dry-run itself, so a bad
    request fails here exactly as it fails for the pilot and is never widened silently.
    The walk stops at the statement budget and reports how far it actually got.
    ``walk=False`` reports the real result alone, cheaply, and says in ``truncated`` that
    the cause numbers are empty because they were not asked for.
    """
    window = auto._impact_window(hours)
    clamped = _clamp(limit, MAX_CAUSE_DECISIONS, "limit")
    budget = _Budget(_clamp(max_queries, MAX_QUERY_BUDGET, "max_queries"))
    # First, and unchanged: what the auto path would really do on this cohort today.
    actual = auto.dry_run_recent_qualifications(conn, limit=clamped, hours=window, source=source)
    census = _window_census(conn, window=window, source=source)
    # The census and the cohort selection are reads of this module, so they belong
    # in its ledger even before the walk starts.
    budget.spend(2)
    first, causes = _Tally(), _Tally()
    stats: dict[str, int] = {}
    films: dict[str, int] = {}
    identity_memo: dict[str, dict[str, Any]] = {}
    gallery_memo: dict[tuple[str, str], str | None] = {}
    # Once any relief flag is live the credited identity is per film, so a per-performer
    # cache could answer one film with another film's identity. Only the default memoizes.
    memoizable = not (identity.bound_alias_scope_enabled()
                      and identity.identity_link_evidence_enabled()
                      and auto.independent_metadata_evidence_enabled())
    rows = _walk_cohort(conn, window=window, source=source, clamped=clamped) if walk else []
    for row in rows:
        if budget.exhausted:
            break
        _walk_row(conn, row, budget=budget, identity_memo=identity_memo,
                  gallery_memo=gallery_memo, films=films, memoizable=memoizable,
                  first=first, causes=causes, stats=stats)
    # An unrequested walk is not a disagreement, so the cohort is only compared when both
    # sides actually ran; the registry census is skipped for the same reason.
    cohort = _cohort_agreement(rows, list(actual.get("items") or [])) if walk else {}
    registry = _registry_census(conn) if walk and not budget.exhausted else {}
    return _assemble(
        actual=actual, first=first, causes=causes, stats=stats, films=films, census=census,
        registry=registry, budget=budget, clamped=clamped, window=window, source=source,
        memoizable=memoizable, cohort=cohort, walk=walk,
    )


def _cohort_agreement(rows: list[tuple], items: list[dict[str, Any]]) -> dict[str, int]:
    """Whether the walk and the real result counted the very same decisions.

    Two selections with the same ``WHERE`` and the same ``created_at`` ordering can still
    disagree when decisions share a timestamp, and a future edit to the supported dry-run
    would disagree silently. Comparing the two job-id sets - in memory, counting, never
    printing an id - turns that drift into a number an operator can see.
    """
    walked = {str(row[0]) for row in rows}
    counted = {str(item.get("job_id") or "") for item in items}
    return {"walked_rows": len(walked), "real_rows": len(counted),
            "walked_only": len(walked - counted), "real_only": len(counted - walked)}


def _consistency_stats(stats: dict[str, int], cohort: dict[str, int]) -> dict[str, int]:
    """Agreement of walk and chain, per decision and across the whole cohort."""
    return {
        "checked": stats.get("checked", 0),
        "agreed": stats.get("agreed", 0),
        "diverged": stats.get("diverged", 0),
        "missed_by_walk": stats.get("missed_by_walk", 0),
        **cohort,
    }


def _assemble(*, actual: dict[str, Any], first: _Tally, causes: _Tally, stats: dict[str, int],
              films: dict[str, int], census: dict[str, int], registry: dict[str, Any],
              budget: _Budget, clamped: int, window: int | None, source: str | None,
              memoizable: bool, cohort: dict[str, int], walk: bool) -> dict[str, Any]:
    evaluated = int(actual.get("evaluated") or 0)
    walked = stats.get("walked", 0)
    return {
        "schema": REPORT_SCHEMA,
        "actual": {key: value for key, value in actual.items() if key != "items"},
        "chain_first_refusal": first.as_dict(),
        "co_occurring_causes": causes.as_dict(),
        "films": {
            "decisions": evaluated,
            "distinct_in_cohort": len(films),
            "walked": walked,
            "distinct_walked": causes.distinct_films(),
            "decisions_in_window": census["decisions"],
            "films_in_window": census["films"],
        },
        "truncated": {
            "cohort_clamped": census["decisions"] > clamped,
            "decisions_not_walked": max(0, evaluated - walked),
            "budget_exhausted": budget.exhausted,
            "walk_skipped": not walk,
            "limit": clamped,
        },
        "limits": {
            "max_decisions": MAX_CAUSE_DECISIONS,
            "max_hours": auto.MAX_DRY_RUN_HOURS,
            "max_queries": budget.limit,
            "queries_used": budget.used,
            "hours": window,
            "source": source,
        },
        "consistency": _consistency_stats(stats, cohort),
        "data_availability": {
            "identity_relief_flags": "default_off" if memoizable else "some_enabled",
            "identity_reads_memoized_by_performer": bool(memoizable),
            "consent_locks_held": False,
            "proof_registry": registry,
            "rows_without_video": stats.get("rows_without_video", 0),
        },
        "writes": False,
        "read_only": True,
    }


# ---------------------------------------------------------------------------
# emission guard: the promise this module makes is checked, not asserted
# ---------------------------------------------------------------------------

#: What a report may hold: gate codes, bucket names and numbers. A string that is not a
#: lowercase code has no business in a diagnostic that an operator will paste somewhere.
CODE_PATTERN = re.compile(r"^[a-z][a-z0-9._|/-]{0,63}$")
#: Shapes that name one film, one fingerprint or one path - the three ways a count-only
#: report could still turn into a record about a person.
LEAK_PATTERNS = (
    re.compile(r"telegram:-?\d+:\d+"),
    re.compile(r"\b[0-9a-f]{12,16}\b"),
    re.compile(r"(?:^|[\s\"'/(])(?:/data|/app|/home|/var|/tmp)/"),
)
MAX_REPORT_DEPTH = 4
#: Where a report stops being worth printing: a shape this wrong means the writer of the
#: report is wrong too, and a half-filtered payload is the worst of both outcomes.
MAX_REPORT_VIOLATIONS = 12


def _leaks(text: str) -> bool:
    return any(pattern.search(text) for pattern in LEAK_PATTERNS)


def _safe_path(segments: list[str]) -> str:
    """Where a breach sits, spelled in the report's own alphabet.

    A refusal is printed under the same rules as a report, so the location of an offence has
    to be as safe as the report claims to be: a segment that is not a code, or that looks like
    an identifier, becomes a marker instead of being echoed back.
    """
    parts = [segment if CODE_PATTERN.match(segment) and not _leaks(segment) else "rejected"
             for segment in ["report", *segments]]
    return (".".join(parts)[-64:].lstrip("._-")) or "report"


def _string_violation(text: str, trail: list[str]) -> str | None:
    """Why a string may not be printed: it names something, or it is prose."""
    if _leaks(text):
        return f"identifier:{_safe_path(trail)}"
    if not CODE_PATTERN.match(text):
        return f"free_text:{_safe_path(trail)}"
    return None


def _scan_mapping(node: dict, trail: list[str], depth: int, found: list[str]) -> None:
    if depth >= MAX_REPORT_DEPTH:
        found.append(f"too_deep:{_safe_path(trail)}")
        return
    for key, value in node.items():
        name = str(key)
        if not CODE_PATTERN.match(name):
            found.append(f"key:{_safe_path(trail + [name])}")
        _scan_node(value, trail + [name], depth + 1, found)


def _scan_node(node: Any, trail: list[str], depth: int, found: list[str]) -> None:
    if len(found) >= MAX_REPORT_VIOLATIONS:
        return
    if isinstance(node, dict):
        _scan_mapping(node, trail, depth, found)
    elif isinstance(node, (list, tuple, set, frozenset)):
        # A sequence is a list of things; this report describes a cohort by counting it.
        found.append(f"sequence:{_safe_path(trail)}")
    elif node is not None and not isinstance(node, (bool, int, float)):
        problem = _string_violation(str(node), trail)
        if problem:
            found.append(problem)


def report_violations(payload: Any) -> list[str]:
    """Locations where a payload broke the count-only contract. Never the values.

    An offender is reported as its (sanitized) path plus the kind of breach, because a
    guard that prints the text it rejected has already leaked it.
    """
    found: list[str] = []
    _scan_node(payload, [], 0, found)
    return found


def guard_report(payload: dict[str, Any]) -> dict[str, Any]:
    """The report, or a refusal that says which of its own rules the report broke.

    A refusal is a dict in the same vocabulary, so a caller can print either and an
    operator can tell them apart without reading the payload.
    """
    violations = report_violations(payload)
    if not violations:
        return payload
    kinds: dict[str, int] = {}
    paths: dict[str, str] = {}
    for item in violations:
        kind, _, where = item.partition(":")
        kinds[kind] = kinds.get(kind, 0) + 1
        paths[where] = kind
    return {"schema": REPORT_SCHEMA, "ok": False, "mode": "refused",
            "reason": "report_shape_rejected", "violations": len(violations),
            "violation_kinds": kinds, "violation_paths": paths,
            "writes": False, "read_only": True}

