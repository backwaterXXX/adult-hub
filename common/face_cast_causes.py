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
  temporal, gallery, content, human-will and independent-confirmation checks) per decision
  *outside* the chain, so co-occurring gaps become visible instead of hiding behind the first
  refusal, and it runs them on the **same film row** the writer judges - including
  ``performer_resolution``, the column the confirmation gate weighs;
* the walk is **checked against the chain** rather than trusted: the earliest cause it finds
  must be the very stage the chain stopped at, across the whole chain, and any divergence is
  counted in ``consistency`` instead of being quietly averaged away;
* ``no_write_causes`` tallies the answers the auto path gives **around** the chain - the
  operator switch, the once-per-job replay guard, the pilot's own cap - straight from the
  reused dry-run's rows, so a cohort that writes nothing says whether the switch, a gate or an
  earlier decision is what stopped it;
* it **decides nothing** and creates nothing: no consent, no identity link, no flag, no
  mode change, no audit row.

Output is counts only: every bucket carries ``decisions`` and distinct ``films``, and no
film id, job id, performer name, alias text, cast value, token or verification note is
ever returned, so a report can be pasted into an incident thread without disclosing a
person. The read is bounded twice over - by the cohort clamp and by a statement budget that
meters every statement the run sends, the reused dry-run's own included, charged before it
leaves this module - and a walk that stopped early says so under ``truncated`` rather than
passing a partial cohort off as the whole one. A section the ceiling refused is reported as
unread, never as a zero.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable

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

#: The chain's own precedence, gate for gate, read off ``_collect_block_reason`` and
#: ``evaluate_cast_qualification``. A reason outside this list is one the chain never
#: returns - the walk ran past every gate it names, which is ``would_apply``.
#:
#: The late half is in here on purpose. Comparing only the early gates would make
#: ``consistency`` blind to the very stages where a film is admitted - ``already_in_cast``
#: and the two confirmation outcomes - so a diagnostic that lost a gate could still report
#: a cohort as agreed.
GATE_ORDER = (
    "decision_not_auto",
    "phash_job_not_done", "phash_revision_mismatch",
    "ambiguous_performer_alias", "performer_inactive_or_missing", "performer_name_missing",
    "insufficient_support", "insufficient_temporal_gap", "evidence_moments_absent",
    "evidence_run_unattributed", "evidence_film_mismatch",
    "performer_not_opted_in", "material_not_opted_in", "source_not_opted_in",
    "source_requires_existing_cast",
    "gallery_not_ready", "gallery_model_mismatch", "stale_lookalike_audit", "lookalike_excluded",
    "promo_or_compilation_excluded", "manual_override_present", "rejected_or_skipped_claim",
    "already_in_cast", "no_independent_confirmation", "conflicting_metadata_sources",
)

#: The answers the auto path gives *around* the gate chain, none of which is a gate: the
#: operator switch (``refuse_before_gates`` and the kill switch), the once-per-job replay guard
#: (``_already_recorded_auto_apply``) and the pilot's own cap. ``GATE_ORDER`` cannot rank them -
#: that table is the chain's own precedence, and the suite pins the switch outside it - so
#: without this axis a cohort that writes no film at all reads as a cohort the chain admitted.
SWITCH_REFUSALS = ("settings_unavailable", "decision_not_auto", "mode_off", "kill_switch_off")
ALREADY_DECIDED_REFUSALS = ("already_applied", "already_reverted", "revert_conflict")
OPERATOR_CAP_REFUSALS = ("pilot_apply_cap_reached",)
#: The one code in this axis that is not a reason for writing nothing.
WOULD_WRITE = "would_write"

#: Which of the gate's independent proofs confirmed a film, named by family only. The
#: confirming string the chain returns is ``scene_match:<provider>:<scene id>`` or
#: ``proposal:<provider>`` - a provider label and a record id - so it is folded into one of
#: these codes and never reaches the report.
CONFIRMATION_FAMILIES = ("scene_match", "metadata_review", "cast_proposal", "proposal")

#: The two ways the confirmation gate refuses, spelled as buckets rather than as the chain's
#: own reason: "nothing independent confirmed this" and "the metadata contradicts it" are
#: different things for an operator, and only the first one is answered by writing a proof.
CONFIRMATION_REFUSALS = {"no_independent_confirmation": "confirmation_missing",
                         "conflicting_metadata_sources": "confirmation_contradicted"}

#: A blocking hit whose text a person claimed, versus one a synchronizer copied.
#: ``alias_self_name_mirror`` is in neither set on purpose: it explains nothing alone.
COLLISION_KINDS = (
    identity.KIND_NAME, identity.KIND_ALIAS_EXACT, identity.KIND_CONTRADICTION,
    identity.KIND_TRUNCATED,
)
OVERLAP_KINDS = (identity.KIND_ALIAS_NORMALIZED_ONLY, identity.KIND_ALIAS_UNBOUND)

#: The two ways the identity predicate abstains without ever searching the catalogue
#: (``performer_identity_conflicts.evaluate_identity_conflicts`` returns them as ``err``
#: with an empty hit set). They are refusals of a different kind than a collision.
IDENTITY_ABSTENTION_ERRORS = ("performer_inactive_or_missing", "performer_name_missing")

#: How long a confirmation has stood unchallenged. ``.40`` has no expiry column and no
#: recheck loop (``eligibility50`` E5), so this census is the only honest age signal.
PROOF_AGE_BUCKETS = (("under_30d", 0, 30), ("30_to_90d", 30, 90),
                     ("90_to_365d", 90, 365), ("over_365d", 365, None))

_CONSENT_SELECT = "opt_in_enabled, adult_verified, revoked_at, verified_by, verified_at"
_MATERIAL_SELECT = f"{_CONSENT_SELECT}, allow_without_existing_cast"

#: Every film column a gate in the chain reads, so the walk and the writer judge the same row.
#: ``performer_resolution`` belongs here: the confirmation gate weighs it (a scene credit, a
#: conflicting resolution) and a film that carries one is admitted for a reason the diagnostic
#: would otherwise invent. The current cast always comes from the chain's own gate inputs.
_VIDEO_SELECT = (
    "SELECT id, title, channel_name, performers, scene_match_source, scene_match_external_id, "
    "source_text, source_filename, performer_resolution FROM videos WHERE id = %s"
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


class _BudgetStopped(BaseException):
    """The ledger has no room left, so this statement was never sent.

    A ``BaseException`` because the gate helpers this run re-uses report their own failures,
    and a read that was refused is not a gate that was passed: folding one into the other
    would turn a cost bound into a verdict. Only the owner of the ledger catches it.
    """


class _Budget:
    """Counts the statements the diagnostics send, so cohort cost is a stated number.

    One unit per statement the run really issues, booked *before* the statement is forwarded
    and refused outright once the ceiling is gone, so ``queries_used`` is neither an estimate
    of a larger cost nor a number a nested helper can underspend. A grouped step asks for
    ``room`` first, which decides whether the step is worth starting at all: a row is walked
    whole or reported as abandoned, never half-counted as a verdict.
    """

    def __init__(self, limit: int) -> None:
        self.limit = int(limit)
        self.used = 0
        self.denied = 0

    def room(self, cost: int = 1) -> bool:
        """Whether a step needing ``cost`` reads can still be paid for; books nothing."""
        if self.used + cost > self.limit:
            self.denied += 1
            return False
        return True

    def charge(self) -> bool:
        """Book one real statement, refusing it before it reaches the database."""
        if self.used + 1 > self.limit:
            self.denied += 1
            return False
        self.used += 1
        return True

    @property
    def exhausted(self) -> bool:
        return self.denied > 0


def _statement_head(sql: Any) -> str:
    """The first word of a statement, the form the read-only guards count in.

    Held instead of the statement itself: a query can carry a film id in its parameters and a
    diagnostic that keeps what it sent around keeps it too, long after the report was printed.
    """
    return " ".join(str(sql).split())[:40].lower()


class _MeteredConn:
    """The only connection the diagnostics hand out, so no read escapes the ledger.

    Every helper this module calls - the reused dry-run, the chain a walked row re-runs, the
    consent and registry reads - gets this wrapper, so the ceiling binds the statements the
    nested code issues and not only the ones this module counts by hand. A refused statement
    is refused before it is forwarded: the run cannot spend a read it was denied.
    """

    def __init__(self, conn: Any, budget: _Budget) -> None:
        self._conn = conn
        self._budget = budget
        self.statements: list[str] = []

    def execute(self, sql: Any, params: Any = None) -> Any:
        if not self._budget.charge():
            raise _BudgetStopped
        self.statements.append(_statement_head(sql))
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _gate_stage(reason: Any) -> int:
    """Where a reason sits in the chain: its own stage, or past every gate the chain names."""
    key = str(reason or "")
    return GATE_ORDER.index(key) if key in GATE_ORDER else len(GATE_ORDER)


def _earliest(stages: list[Any]) -> Any:
    """The stage a non-short-circuiting walk would have stopped at."""
    known = [_gate_stage(value) for value in stages if value]
    return min(known) if known else None


def _stopper_axis(reason: str) -> str:
    """Which answer around the chain produced this refusal - or ``gate`` for the chain itself."""
    if reason in SWITCH_REFUSALS:
        return "switch"
    if reason in ALREADY_DECIDED_REFUSALS:
        return "already_decided"
    if reason in OPERATOR_CAP_REFUSALS:
        return "operator_cap"
    return "gate" if reason in GATE_ORDER else "outside_the_chain"


def _stopper_code(item: dict[str, Any]) -> str:
    """One decision's reason for writing nothing, as a countable code.

    The decision is read from the reused dry-run's own row rather than re-derived: a preview
    that disagrees with ``actual`` would be a second implementation of the gate, which is the
    failure mode this module exists to avoid.
    """
    verdict = str(item.get("verdict") or "")
    if verdict == "would_apply":
        return WOULD_WRITE
    reason = str(item.get("reason") or "") or verdict
    return f"{_stopper_axis(reason)}|{reason}" if reason else "answer_absent"


def _stopper_tally(items: list[dict[str, Any]]) -> _Tally:
    """Why the pipeline writes nothing, per decision and per film. Counts, never records.

    A film key is this run's own row number, so two decisions on one film stay one film here
    exactly as they do in every other bucket of the report.
    """
    tally = _Tally()
    keys: dict[str, int] = {}
    for item in items:
        video_id = str(item.get("video_id") or "")
        if not video_id:
            continue
        tally.add(_stopper_code(item), keys.setdefault(video_id, len(keys) + 1))
    return tally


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


def _present(kind: str, value: Any, tally: _Tally, film_key: int, *, asked: bool = True) -> None:
    """Whether the consent row exists at all - a different fact from what it says.

    ``asked`` keeps the two kinds of silence apart. A subject nobody queried (no channel key
    to look up, no material row to ask about) has no row to be absent, and saying so would
    point an operator at a missing grant that was never the question.
    """
    if not asked:
        return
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
    # With no key there was no row to look for, so the presence fact is not owed here;
    # ``consent_channel_keys_unavailable`` already says what is actually unknown.
    _present("channel", rows, tally, film_key, asked=bool(keys))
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
    if not budget.room(3):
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
    elif str(report.get("err") or "") in IDENTITY_ABSTENTION_ERRORS:
        # The predicate gave up before searching: no active catalogue row, or no name to
        # search by. An empty hit set here is an unexamined identity, not a clean one.
        tally.add("identity_unexamined", film_key)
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
    """One walked decision, and the ledger's own say in whether it could finish.

    The chain this row replays sends statements of its own, so the meter can refuse one of
    them halfway through. A row that stopped part-way is booked as abandoned instead of judged
    on the gates it did reach: a cause this run never read is not a finding about the film, and
    an agreement computed from half a chain would be the budget's disagreement, not the data's.
    """
    try:
        _walk_row_gates(conn, row, budget=budget, identity_memo=identity_memo,
                        gallery_memo=gallery_memo, films=films, memoizable=memoizable,
                        first=first, causes=causes, stats=stats)
    except _BudgetStopped:
        stats["walks_incomplete"] = stats.get("walks_incomplete", 0) + 1


def _walk_row_gates(conn: Any, row: tuple, *, budget: _Budget,
                    identity_memo: dict[str, dict[str, Any]],
                    gallery_memo: dict[tuple[str, str], str | None],
                    films: dict[str, int], memoizable: bool, first: _Tally, causes: _Tally,
                    stats: dict[str, int]) -> None:
    """Every gate one stored decision would meet, counted without short-circuit."""
    job_id, video_id, model_version, level, performer_id, support, token = (
        str(row[0]), str(row[1]), row[2], str(row[3]), str(row[4]), row[5], row[6])
    if not budget.room(1):   # the film row the gate is judged on
        return
    vrow = conn.execute(_VIDEO_SELECT, (video_id,)).fetchone()
    if vrow is None:
        # The decision names a film this database does not hold: nothing can be said
        # about its causes, and that is an availability finding, not a refusal.
        stats["rows_without_video"] = stats.get("rows_without_video", 0) + 1
        return
    film_key = films.setdefault(video_id, len(films) + 1)
    stats["walked"] = stats.get("walked", 0) + 1
    # The gate's own film row, column for column: what ``dry_run_cast_qualification`` hands
    # ``evaluate_cast_qualification`` is what this walk hands it, including the provider
    # resolution the confirmation gate weighs. A narrower row would make the walk judge a
    # different film than the writer does.
    video_row = {"id": video_id, "title": vrow[1], "channel_name": vrow[2], "performers": vrow[3],
                 "scene_match_source": vrow[4], "scene_match_external_id": vrow[5],
                 "source_text": vrow[6], "source_filename": vrow[7],
                 "performer_resolution": vrow[8]}
    summary = {"level": level or "no_result", "performer_id": performer_id,
               "support": int(support or 0)}
    if not budget.room(7):   # the replay and the chain the walk re-runs
        stats["walks_incomplete"] = stats.get("walks_incomplete", 0) + 1
        return
    shadow = auto.evidence_replay(conn, job_id, model_version, run_token=token, video_id=video_id)

    # The chain's first refusal, taken from the chain itself: the walk never invents one.
    chain = auto.evaluate_cast_qualification(
        conn, video_row=video_row, job_id=job_id, summary=summary, shadow_payload=shadow,
        lock=False)
    chain_reason = chain.get("reason")
    first.add(str(chain_reason or "would_apply"), film_key)
    if not budget.room(4):
        stats["walks_incomplete"] = stats.get("walks_incomplete", 0) + 1
        return

    if memoizable and performer_id in identity_memo:
        report = identity_memo[performer_id]
    else:
        report = auto._video_identity(conn, video_row, performer_id)
        if memoizable:
            identity_memo[performer_id] = report
    _attribute_identity(report, causes, film_key)
    temporal = auto._check_temporal_support(summary, shadow)
    causes.add(f"temporal_{temporal or 'supported'}", film_key)
    gallery = _gallery_verdict(
        conn, performer_id, str(shadow.get("model_version") or "").strip() or None,
        memo=gallery_memo, budget=budget, tally=causes, film_key=film_key)
    consent = _read_consent(conn, performer_id=performer_id, video_id=video_id,
                            channel_name=vrow[2], existing_cast=chain["current_cast"],
                            budget=budget, tally=causes, film_key=film_key)
    late = _walk_late_gates(conn, video_row=video_row, performer_id=performer_id,
                            alias_keys=report["alias_keys"], chain=chain, level=level,
                            performer_present=bool(performer_id), budget=budget, tally=causes,
                            film_key=film_key)
    if budget.exhausted:
        # A gate this row never reached is not a gate the walk found open: comparing the
        # partial list against the chain would book a disagreement the budget caused.
        stats["walks_incomplete"] = stats.get("walks_incomplete", 0) + 1
        return
    # Every gate the chain runs, in the chain's own order, from the walk's own reads.
    _tally_consistency(chain_reason, [
        None if (level == "auto" and performer_id) else "decision_not_auto",
        chain.get("job_err"), report.get("err"), temporal, consent, gallery, *late], stats)


def _confirmation_code(confirming_source: Any) -> str:
    """Which proof admitted this film, as a family. The chain's own string is never echoed.

    ``scene_match:stashdb:42`` names a provider and one of its records, and a report that
    printed it would be a per-film record after all - so only the route head survives, and
    only when it is one the gate can actually return.
    """
    if not confirming_source:
        return "confirmation_none"
    route = str(confirming_source).split(":", 1)[0].casefold()
    return (f"confirmation_{route}" if route in CONFIRMATION_FAMILIES
            else "confirmation_unclassified")


def _gallery_verdict(conn: Any, performer_id: str, model_version: str | None, *,
                     memo: dict[tuple[str, str], str | None], budget: _Budget,
                     tally: _Tally, film_key: int) -> str | None:
    """Gallery and lookalike freshness, once per (performer, model) inside one snapshot.

    ``audit_freshness`` is a global read, so re-running it per decision would multiply a
    whole-catalogue count by the cohort size for an answer that cannot move inside one
    read-only transaction. Memoizing it is a cost bound, not a different judgement.
    """
    if not budget.room(1):
        tally.add("gallery_unread", film_key)
        return None
    key = (str(performer_id), str(model_version or ""))
    if key not in memo:
        memo[key] = auto._check_gallery_and_audit(conn, performer_id, model_version)
    verdict = memo[key]
    # ``_check_gallery_and_audit`` already names gallery findings with the family prefix, so
    # the code is the verdict with that prefix folded away: one ``gallery_``, never two.
    tally.add(f"gallery_{(verdict or 'ready').removeprefix('gallery_')}", film_key)
    return verdict


def _tally_consistency(chain_reason: Any, stages: list[Any], stats: dict[str, int]) -> None:
    """Assert the walk stops where the chain stopped, or say which one disagrees.

    The chain short-circuits, so an earlier stage can hide every later one. The walk sees
    all of them, and its *earliest* must still be the stage the chain named - otherwise
    the diagnostic has drifted away from the gate it claims to explain. The list spans the
    whole chain, so a film admitted by a scene credit and a film refused by a contradictory
    one cannot both land on "past the early gates".
    """
    stats["checked"] = stats.get("checked", 0) + 1
    expected = _earliest(stages)
    chain_stage = _gate_stage(chain_reason)
    if chain_reason and chain_stage >= len(GATE_ORDER):
        # A reason the writer can return that this table does not name: agreement would be
        # a guess, so the row is reported as uncomparable rather than counted as agreed.
        stats["chain_stage_unmapped"] = stats.get("chain_stage_unmapped", 0) + 1
        return
    if expected is None:
        if chain_stage < len(GATE_ORDER):
            stats["missed_by_walk"] = stats.get("missed_by_walk", 0) + 1
        else:
            stats["agreed"] = stats.get("agreed", 0) + 1
        return
    if expected == chain_stage:
        stats["agreed"] = stats.get("agreed", 0) + 1
    else:
        stats["diverged"] = stats.get("diverged", 0) + 1


def _veto_gates(conn: Any, *, video_id: str, performer_id: str, alias_keys: set[str],
                budget: _Budget, tally: _Tally, film_key: int) -> list[str | None]:
    """The two late refusals a person caused: an override, and a claim already turned down."""
    if not budget.room(2):
        tally.add("late_gates_unread", film_key)
        return [None, None]
    reasons: list[str | None] = []
    if auto._has_manual_override(conn, video_id):
        tally.add("manual_override_present", film_key)
        reasons.append("manual_override_present")
    else:
        reasons.append(None)
    if auto._has_rejected_claim(conn, video_id, performer_id, alias_keys):
        tally.add("rejected_or_skipped_claim", film_key)
        reasons.append("rejected_or_skipped_claim")
    else:
        reasons.append(None)
    return reasons


def _cast_state(current_cast: list[str], alias_keys: set[str],
                tally: _Tally, film_key: int) -> str | None:
    """What the film's cast already looks like next to this candidate. Costs no read."""
    if auto._in_current_cast(current_cast, alias_keys):
        tally.add("already_in_cast", film_key)
        return "already_in_cast"
    tally.add("cast_empty" if not current_cast else "cast_nonempty_candidate_absent", film_key)
    return None


def _confirmation(conn: Any, *, video_row: dict[str, Any], performer_id: str,
                  alias_keys: set[str], budget: _Budget, tally: _Tally,
                  film_key: int) -> str | None:
    """The independent-confirmation gate, re-run on the same row the gate sees.

    This is where a film is admitted, and the answer arrives as a provider label and a scene
    id that must not be printed - so the outcome is folded into ``confirmation_*`` families.
    """
    if not budget.room(3):
        tally.add("confirmation_unread", film_key)
        return None
    confirming_source, conf_err = auto._find_independent_confirmation(
        conn, video_row, performer_id, alias_keys)
    tally.add(CONFIRMATION_REFUSALS[conf_err] if conf_err in CONFIRMATION_REFUSALS
              else _confirmation_code(confirming_source), film_key)
    return conf_err


def _walk_late_gates(conn: Any, *, video_row: dict[str, Any], performer_id: str,
                     alias_keys: set[str], chain: dict[str, Any], level: str,
                     performer_present: bool, budget: _Budget, tally: _Tally,
                     film_key: int) -> list[str | None]:
    """The gates that outlive a mode switch, and their refusals in the chain's own order.

    Every one of them is counted, because the point of the walk is what *else* is wrong with
    the film. The reads are short-circuited only where the chain itself would not have paid
    for them, so ``consistency`` compares the whole chain - including the confirmation gate,
    where a film is admitted or refused for a reason the early stages say nothing about.
    """
    video_id = str(video_row["id"])
    tally.add(f"job_{chain.get('job_err') or 'ok'}", film_key)
    if not chain.get("phash_fp"):
        tally.add("job_fingerprint_absent", film_key)
    combined = " ".join(str(video_row.get(key) or "")
                        for key in ("title", "source_text", "source_filename"))
    promo = bool(auto._PROMO_OR_COMPILATION_RE.search(combined))
    tally.add("content_promo_or_compilation" if promo else "content_plain", film_key)
    reasons: list[str | None] = ["promo_or_compilation_excluded" if promo else None]
    if level != "auto" or not performer_present:
        tally.add("decision_not_auto", film_key)
        return reasons + [None, None, None, None]
    reasons.extend(_veto_gates(conn, video_id=video_id, performer_id=performer_id,
                               alias_keys=alias_keys, budget=budget, tally=tally,
                               film_key=film_key))
    reasons.append(_cast_state(chain["current_cast"], alias_keys, tally, film_key))
    if any(reasons):
        # The chain stops before the confirmation gate on any of these, and a refusal the
        # writer never reaches is not a cause worth a second read here.
        reasons.append(None)
        return reasons
    reasons.append(_confirmation(conn, video_row=video_row, performer_id=performer_id,
                                 alias_keys=alias_keys, budget=budget, tally=tally,
                                 film_key=film_key))
    return reasons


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

    The budget is a ceiling on real reads, taken from the first statement of the run: the
    connection handed to every helper is metered, so the reused dry-run, the chain a walked
    row re-runs and the census read are all bound by it, and a step the caller did not pay
    for is refused before it is issued. A half-read section is reported as unread rather than
    as a zero, so ``limits.queries_used`` is the run's cost and nothing is a measurement that
    was never taken.
    """
    window = auto._impact_window(hours)
    clamped = _clamp(limit, MAX_CAUSE_DECISIONS, "limit")
    budget = _Budget(_clamp(max_queries, MAX_QUERY_BUDGET, "max_queries"))
    metered = _MeteredConn(conn, budget)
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
    # First, and unchanged: what the auto path would really do on this cohort today. The step is
    # planned before it is issued and metered statement by statement, so a budget too small for
    # the reused dry-run sends the part it paid for and reports the section as unread.
    actual, _ = _grouped(
        budget, 2,
        lambda: auto.dry_run_recent_qualifications(
            metered, limit=clamped, hours=window, source=source),
        empty={})
    census, _ = _grouped(budget, 1,
                         lambda: _window_census(metered, window=window, source=source),
                         wanted=bool(actual), empty={})
    # A cohort nobody can walk is a read spent on a list this run will not use: the ceiling that
    # already refused another step refuses this one too, and the section reports as unread.
    cohort_wanted = walk and not budget.exhausted
    rows, cohort_refused = _grouped(
        budget, 1,
        lambda: _walk_cohort(metered, window=window, source=source, clamped=clamped),
        wanted=cohort_wanted, empty=[])
    if walk and (cohort_refused or not cohort_wanted):
        stats["cohort_unread"] = 1
    for row in rows:
        if budget.exhausted:
            break
        _walk_row(metered, row, budget=budget, identity_memo=identity_memo,
                  gallery_memo=gallery_memo, films=films, memoizable=memoizable,
                  first=first, causes=causes, stats=stats)
    # An unrequested walk is not a disagreement, so the cohort is only compared when both
    # sides actually ran; the registry census is skipped for the same reason. A registry cut in
    # half would answer "how much proof exists" with the part of the question this run got to
    # ask, which is not the same number at all.
    cohort = (_cohort_agreement(rows, list(actual.get("items") or []))
              if walk and actual else {})
    registry, _ = _grouped(budget, 5, lambda: _registry_census(metered),
                           wanted=walk, empty={})
    return _assemble(
        actual=actual, first=first, causes=causes, stats=stats, census=census,
        registry=registry, budget=budget, clamped=clamped, window=window, source=source,
        memoizable=memoizable, cohort=cohort, walk=walk,
    )


def _grouped(budget: _Budget, cost: int, reader: Callable[[], Any], *,
             wanted: bool = True, empty: Any = None) -> tuple[Any, bool]:
    """One grouped read: planned before it starts, metered while it runs.

    ``cost`` is the minimum the step needs to be worth beginning; the meter on the connection
    still binds every statement it sends, so a helper that reads more than it was planned for is
    stopped rather than passed. The second result says whether the ceiling refused the step,
    which is the difference between "this cohort is empty" and "this run did not read it".
    """
    if not wanted:
        return empty, False
    if not budget.room(cost):
        return empty, True
    try:
        return reader(), False
    except _BudgetStopped:
        return empty, True


def _cohort_film_count(items: list[dict[str, Any]]) -> int:
    """Distinct films in the cohort, from the real dry-run's own rows.

    Counting the walked films instead would make ``--actual-only`` report zero films for a
    cohort with decisions in it, and would quietly shrink whenever the statement budget ran
    out - a number that moves with the diagnostic's own cost is not a fact about the data.
    """
    return len({str(item.get("video_id") or "") for item in items if item.get("video_id")})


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
        # Rows whose walk stopped short of the last gate: comparing their partial cause list
        # against the chain would book a disagreement the statement budget caused, so they are
        # counted here instead of inside ``checked``.
        "not_compared": stats.get("walks_incomplete", 0),
        # A writer reason this module's table does not name: the row is reported rather than
        # silently agreed, because an unknown gate is exactly what this check exists to catch.
        "chain_stage_unmapped": stats.get("chain_stage_unmapped", 0),
        **cohort,
    }


def _assemble(*, actual: dict[str, Any], first: _Tally, causes: _Tally, stats: dict[str, int],
              census: dict[str, int], registry: dict[str, Any],
              budget: _Budget, clamped: int, window: int | None, source: str | None,
              memoizable: bool, cohort: dict[str, int], walk: bool) -> dict[str, Any]:
    evaluated = int(actual.get("evaluated") or 0)
    walked = stats.get("walked", 0)
    items = list(actual.get("items") or [])
    # An empty section here means the meter refused it, not that the cohort is empty. Those
    # two answers have to stay apart in the report: a zero an operator can act on is a
    # measurement, and a zero this run never paid for is not one.
    verdicts_read = bool(actual)
    census_read = bool(census)
    return {
        "schema": REPORT_SCHEMA,
        "actual": {key: value for key, value in actual.items() if key != "items"},
        "chain_first_refusal": first.as_dict(),
        "co_occurring_causes": causes.as_dict(),
        # The switch, the replay guard and the pilot cap are not gates, so they are absent from
        # the two buckets above by design. This is where they belong: the reason a cohort that
        # passes every gate still writes nothing.
        "no_write_causes": _stopper_tally(items).as_dict(),
        "films": {
            "decisions": evaluated if verdicts_read else None,
            # The cohort's own films, from the reused dry-run's rows: a number about the data,
            # stable under ``--actual-only`` and under a budget that stopped the walk.
            "distinct_in_cohort": _cohort_film_count(items) if verdicts_read else None,
            "walked": walked,
            "distinct_walked": causes.distinct_films(),
            "decisions_in_window": census["decisions"] if census_read else None,
            "films_in_window": census["films"] if census_read else None,
        },
        "truncated": {
            "cohort_clamped": census["decisions"] > clamped if census_read else None,
            "decisions_not_walked": max(0, evaluated - walked) if verdicts_read else None,
            "budget_exhausted": budget.exhausted,
            "rows_abandoned_mid_walk": stats.get("walks_incomplete", 0),
            "cohort_unread": bool(stats.get("cohort_unread", 0)),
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
            # An empty registry means "not read" (no walk, or no budget left), never "no
            # proof exists": the two are different answers to an operator's question.
            "proof_registry_read": bool(registry),
            # The same rule for the two reads the walk stands on. A refused cohort census is
            # not a window without decisions, and a reused dry-run the meter stopped is not a
            # cohort the auto path would leave alone.
            "real_verdicts_read": verdicts_read,
            "window_census_read": census_read,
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
