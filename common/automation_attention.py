"""What the automation needs a person to do, and what it merely suggests.

The queue has one shape and two meanings. A claim that would assign a name to a film
is a *suggestion*: the library keeps working while it waits, and reading it is a
choice. A claim whose write is blocked, a failed pass, an undo that could not finish,
or a hand-written value standing in the way is a *problem*: it will not resolve itself
and someone should know. Reading the queue as one list hid that difference and turned
158 optional suggestions a day into 158 tasks.

This module is the single place that decides which is which, so the panel, the digest
and the tests cannot drift apart:

* ``REQUIRED`` - something is stuck, unsafe or broken; it stays broken until a person
  looks, and the panel shows it without a cap;
* ``OPTIONAL`` - a suggestion whose skipping changes nothing about availability; it is
  counted, aged and grouped, never alarmed;
* ``WAITING`` - a claim waiting for the world to change (a name, a source, a refreshed
  audit). It needs nobody at all, so it is a number, not a row.

The classification is deliberately a table keyed by rule id: every rule already
explains itself, and a new rule cannot quietly fall into "a person must look".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

REQUIRED = "required"
OPTIONAL = "optional"
WAITING = "waiting"

CLASSIFIER_VERSION = 2
#: The policy layer that turns an evaluated optional suggestion into history.
#: Bumping this value makes earlier policy closures eligible for one fresh
#: evaluation without treating them as a human rejection.
POLICY_VERSION = 2

#: The four things a policy pass can do with a claim.  They are deliberately
#: derived from the one table below instead of living in a second rule engine.
DISPOSITION_AUTOMATIC = "automatic"
DISPOSITION_ARCHIVE = "archive"
DISPOSITION_WAIT = "wait"
DISPOSITION_REQUIRED = "required"

#: Every decision the engine can reach, classified once.
RULE_CLASS: dict[str, str] = {
    # A person decides who is on a film; until then nothing is missing from the library.
    "review.identity_assignment": OPTIONAL,
    "review.name_alias_confirmed": OPTIONAL,
    "review.name_ambiguous": OPTIONAL,
    "review.metadata_decision": OPTIONAL,
    "review.unclassified": OPTIONAL,
    # A hand-written value is in the way: the write cannot happen without a decision,
    # and ignoring it would silently drop what a person wrote.
    "review.manual_override": REQUIRED,
    # A merge that could not reconcile two casts completed anyway: the film kept its
    # cast, and the withheld names are extra. That is a suggestion - unless the
    # surviving film is left with no cast at all, where the withheld names are the
    # only record of who was on it. ``CAST_CONFLICT_UNSAFE_SQL`` moves those rows to
    # the required list, one by one.
    "review.cast_conflict": OPTIONAL,
    "recovery.lost_cast": OPTIONAL,
    # Nothing is written and nobody is asked: these wait for the world to change.
    "defer.name_unknown_in_catalog": WAITING,
    "defer.source_unavailable": WAITING,
    # A source error that stopped being a retry. Filed by common.external_metadata on the
    # register's behalf, with no proposal behind it, and a horizon that ends by itself.
    "defer.source_quarantine": WAITING,
    "defer.source_exhausted": WAITING,
    "defer.source_unsupported": WAITING,
    "defer.stale_audit": WAITING,
    "defer.rules_disabled": WAITING,
    "auto_apply.already_satisfied": WAITING,
    "auto_apply.formatting_only": WAITING,
    "auto_apply.published_metadata": WAITING,
    "auto_apply.canonical_credit_spelling": WAITING,
    "auto_apply.confirmed_scene_credit": WAITING,
    "reject.unknown_video": WAITING,
    "reject.invalid_claim": WAITING,
    "reject.repeated_rejection": WAITING,
}

#: A blocked write is a problem only once waiting has stopped being plausible.
BLOCKED_AFTER_HOURS = 24

#: When a cast conflict stops being a suggestion. The claim holds names a duplicate
#: merge could not reconcile; while the surviving film still carries a cast, those
#: names are an addition somebody may make whenever they like. If the film is left
#: with no cast at all, they are the only record of who was on it, and a miss is data
#: loss rather than a missed extra - so those rows stay in "needs attention".
CAST_CONFLICT_UNSAFE_SQL = (
    "s.rule_id = 'review.cast_conflict' AND NOT EXISTS ("
    "SELECT 1 FROM videos v WHERE v.id = p.video_id"
    " AND coalesce(jsonb_array_length(coalesce(v.performers, '[]'::jsonb)), 0) > 0)")

_WORDS = {
    # Suggestions: a row still has to explain itself, or it reads like a task.
    "review.identity_assignment": (
        "A name is suggested for a film",
        "A performer was recognised on the film, but naming them is a person's call. "
        "Nothing is missing from the library while this waits.",
        "Name the performer when you feel like it; skipping it costs nothing."),
    "review.name_alias_confirmed": (
        "A familiar performer, spelled differently",
        "The name matches an alias somebody already confirmed, so it is very likely "
        "the same person. It waits like every other name does.",
        "Confirm the spelling when you feel like it."),
    "review.name_ambiguous": (
        "A name that fits more than one performer",
        "Two catalog entries match the claim, and the automation does not guess "
        "between people.",
        "Pick the performer when you feel like it."),
    "review.metadata_decision": (
        "Published metadata could be written",
        "The claim would change published fields, so it is shown before it is written.",
        "Read the change and apply it when you feel like it."),
    "review.unclassified": (
        "A claim no rule covers yet",
        "The claim arrived but no rule matches it; a later update may cover it.",
        "Read it, or leave it until a rule exists."),
    "recovery.lost_cast": (
        "Cast an earlier merge dropped",
        "These names were removed by a merge and can be restored. The film works "
        "without them, and nothing is restored on its own.",
        "Restore the cast when you feel like it."),
    "review.manual_override": (
        "A hand-written value is in the way",
        "Automation will not overwrite a field a person set. The claim waits, the "
        "stored value stays, and nothing is lost while it waits.",
        "Read the claim: keep the hand-written value, or write the suggested one."),
    "review.cast_conflict": (
        "Two sources disagree about the cast",
        "A duplicate merge kept the surviving film's cast and withheld the names it "
        "could not reconcile. The merge completed; the withheld names wait here.",
        "Decide whether the withheld names belong to the surviving film."),
    "review.cast_conflict:unsafe": (
        "A merge left a film with no cast, and withheld names",
        "The surviving film carries no cast at all, so the names the merge withheld "
        "are the only record of who was on it. Ignoring them would lose that record.",
        "Decide whether the withheld names belong to the surviving film."),
    "defer.stale_audit": (
        "A write is blocked by an out-of-date gallery audit",
        "The claim leans on the stored lookalike audit, which was computed before the "
        "galleries changed. Using it as proof of safety is not allowed.",
        "Refresh the audit; the claims that leaned on it are decided afterwards."),
    "defer.rules_disabled": (
        "Nothing may write: the rules that could decide these are switched off",
        "An operator switched off every rule that could decide these claims, so they "
        "wait with a backoff and no decision is made either way.",
        "Switch a deciding rule back on, or leave them waiting on purpose."),
}


@dataclass
class Issue:
    """One problem or suggestion, with everything a reader needs to judge it."""

    key: str
    kind: str
    title: str
    reason: str
    next_step: str
    count: int
    films: int
    oldest_days: float
    last_at: Any = None
    sample_proposal_id: str | None = None
    sample_video_id: str | None = None
    rule_ids: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "kind": self.kind, "title": self.title,
            "reason": self.reason, "next_step": self.next_step,
            "count": int(self.count), "films": int(self.films),
            "oldest_days": round(float(self.oldest_days), 2),
            "last_at": self.last_at, "sample_proposal_id": self.sample_proposal_id,
            "sample_video_id": self.sample_video_id,
            "rule_ids": list(self.rule_ids),
        }


def classify(rule_id: str | None, *, decision: str | None = None) -> str:
    """The class of one rule's outcome; unknown rules are problems, never suggestions.

    An unclassified rule means the table above is incomplete, and an incomplete table
    is exactly the situation where a person should look rather than a claim quietly
    becoming optional.
    """
    if decision == "review" and not rule_id:
        return REQUIRED
    if rule_id is None:
        return WAITING
    return RULE_CLASS.get(str(rule_id), REQUIRED)


def policy_disposition(rule_id: str | None, decision: str | None) -> str:
    """The one backend contract for what happens to an evaluated claim.

    ``automatic`` writes only what the existing ``auto_apply`` rules proved,
    ``archive`` keeps an optional suggestion as history instead of leaving it in
    the manual queue, ``wait`` leaves a claim pending for new data, and
    ``required`` is reserved for real failures, unresolved conflicts, and the
    unsafe lost-cast case.  The classification table above remains the single
    source of truth; this function only maps (rule, decision) to an action.
    """
    if decision == "auto_apply":
        return DISPOSITION_AUTOMATIC
    if decision == "reject":
        return DISPOSITION_ARCHIVE
    if decision == "defer":
        return DISPOSITION_WAIT
    if decision == "review":
        return (DISPOSITION_ARCHIVE if classify(rule_id, decision=decision) == OPTIONAL
                else DISPOSITION_REQUIRED)
    if rule_id is None:
        return DISPOSITION_WAIT
    kind = classify(rule_id, decision=decision)
    if kind == OPTIONAL:
        return DISPOSITION_ARCHIVE
    if kind == WAITING:
        return DISPOSITION_WAIT
    return DISPOSITION_REQUIRED


def archives_optional_suggestion(rule_id: str | None, decision: str | None) -> bool:
    """Whether a review outcome is ordinary optional history, not manual work."""
    return decision == "review" and policy_disposition(rule_id, decision) == DISPOSITION_ARCHIVE


def _age_days(value: Any, now: float) -> float:
    """Timestamps arrive as datetimes or as epoch seconds, depending on the column."""
    if value is None:
        return 0.0
    moment: float
    if isinstance(value, (int, float)):
        moment = float(value)
    else:
        try:
            moment = float(value.timestamp())
        except AttributeError:
            return 0.0
    return max(0.0, (now - moment) / 86400.0)


def _words(rule_ids: Iterable[str]) -> tuple[str, str, str]:
    for rule_id in rule_ids:
        if rule_id in _WORDS:
            return _WORDS[rule_id]
    return ("A claim needs a decision",
            "The automation reached a conclusion only a person may make.",
            "Read the claim and decide.")


def optional_groups(conn, *, limit: int = 20) -> list[Issue]:
    """Suggestions waiting for a person, grouped by the rule that raised them."""
    import time

    now = time.time()
    # Only the rules this module calls optional. A review that is a problem (a
    # blocked write, a conflict) belongs on the other list, and listing it in both
    # would make the backlog look twice as large as it is.
    rules = tuple(sorted(rule_id for rule_id, kind in RULE_CLASS.items() if kind == OPTIONAL))
    rows = conn.execute(
        "SELECT s.rule_id, count(*) AS claims, count(DISTINCT p.video_id) AS films,"
        "       min(p.created_at) AS oldest, max(s.evaluated_at) AS last_at,"
        "       (array_agg(p.proposal_id ORDER BY p.created_at))[1] AS sample"
        " FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE s.decision = 'review' AND p.status = 'pending'"
        "   AND s.rule_id = ANY(%s)"
        # A conflict that would lose a cast is not a suggestion; it is listed below.
        f"   AND NOT ({CAST_CONFLICT_UNSAFE_SQL})"
        " GROUP BY s.rule_id ORDER BY count(*) DESC LIMIT %s",
        (list(rules), max(1, min(int(limit), 200))),
    ).fetchall()
    groups = []
    for rule_id, claims, films, oldest, last_at, sample in rows:
        title, reason, step = _words([str(rule_id)])
        groups.append(Issue(
            key=str(rule_id), kind=OPTIONAL, title=title, reason=reason, next_step=step,
            count=int(claims or 0), films=int(films or 0),
            oldest_days=_age_days(oldest, now), last_at=last_at,
            sample_proposal_id=str(sample) if sample else None,
            rule_ids=(str(rule_id),)))
    return groups


def required_groups(conn, *, hours: int = 168, limit: int = 20) -> list[Issue]:
    """Problems: failed passes, unfinished undos, blocked writes, real conflicts."""
    import time

    now = time.time()
    groups: list[Issue] = []

    failed = conn.execute(
        "SELECT d.rule_id, count(DISTINCT coalesce(d.proposal_id, d.decision_id::text)),"
        "       count(DISTINCT d.video_id), max(d.at),"
        "       (array_agg(d.proposal_id ORDER BY d.at DESC, d.decision_id DESC))[1],"
        "       (array_agg(d.video_id ORDER BY d.at DESC, d.decision_id DESC))[1], min(d.at)"
        " FROM automation_decisions d"
        " LEFT JOIN video_proposals p ON p.proposal_id = d.proposal_id"
        " WHERE d.outcome = 'failed'"
        "   AND d.reverted_at IS NULL"
        "   AND (p.proposal_id IS NULL OR p.status = 'pending')"
        "   AND NOT EXISTS ("
        "       SELECT 1 FROM automation_decisions newer"
        "       WHERE newer.proposal_id = d.proposal_id"
        "         AND (newer.at > d.at OR (newer.at = d.at AND newer.decision_id > d.decision_id))"
        "         AND newer.outcome <> 'failed'"
        "   )"
        " GROUP BY d.rule_id ORDER BY count(*) DESC",
    ).fetchall()
    for rule_id, count, films, last_at, sample, video, oldest in failed:
        groups.append(Issue(
            key="failed:" + str(rule_id), kind=REQUIRED,
            title="A pass failed on this claim",
            reason="The write raised an error and was rolled back to its own savepoint; "
                   "the claim is untouched and the rest of the batch continued.",
            next_step="Read the failure, then decide the claim by hand or let it retry.",
            count=int(count or 0), films=int(films or 0),
            oldest_days=_age_days(oldest, now), last_at=last_at,
            sample_proposal_id=str(sample) if sample else None,
            sample_video_id=str(video) if video else None,
            rule_ids=(str(rule_id),)))

    blocked = conn.execute(
        "SELECT s.rule_id, count(*), count(DISTINCT p.video_id), max(s.evaluated_at),"
        "       (array_agg(p.proposal_id ORDER BY p.created_at))[1], min(p.created_at)"
        " FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE s.decision = 'defer' AND p.status = 'pending'"
        "   AND s.rule_id IN ('defer.stale_audit', 'defer.rules_disabled')"
        "   AND s.evaluated_at <= CURRENT_TIMESTAMP - make_interval(hours => %s)"
        " GROUP BY s.rule_id ORDER BY count(*) DESC", (BLOCKED_AFTER_HOURS,)).fetchall()
    for rule_id, count, films, last_at, sample, oldest in blocked:
        title, reason, step = _words([str(rule_id)])
        groups.append(Issue(
            key="blocked:" + str(rule_id), kind=REQUIRED, title=title, reason=reason,
            next_step=step, count=int(count or 0), films=int(films or 0),
            oldest_days=_age_days(oldest, now), last_at=last_at,
            sample_proposal_id=str(sample) if sample else None,
            rule_ids=(str(rule_id),)))

    conflicts = conn.execute(
        "SELECT s.rule_id, count(*), count(DISTINCT p.video_id), max(s.evaluated_at),"
        "       (array_agg(p.proposal_id ORDER BY p.created_at))[1], min(p.created_at)"
        " FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE s.decision = 'review' AND p.status = 'pending'"
        "   AND s.rule_id IN ('review.manual_override', 'review.cast_conflict')"
        f"   AND (s.rule_id <> 'review.cast_conflict' OR ({CAST_CONFLICT_UNSAFE_SQL}))"
        " GROUP BY s.rule_id ORDER BY count(*) DESC", ()).fetchall()
    for rule_id, count, films, last_at, sample, oldest in conflicts:
        if str(rule_id) == "review.cast_conflict":
            title, reason, step = _words(["review.cast_conflict:unsafe"])
        else:
            title, reason, step = _words([str(rule_id)])
        groups.append(Issue(
            key="conflict:" + str(rule_id), kind=REQUIRED, title=title, reason=reason,
            next_step=step, count=int(count or 0), films=int(films or 0),
            oldest_days=_age_days(oldest, now), last_at=last_at,
            sample_proposal_id=str(sample) if sample else None,
            rule_ids=(str(rule_id),)))

    # A rule the table does not classify yet is still a problem until table has
    # caught up: the alternative is a review claim nobody ever sees.
    unknown = conn.execute(
        "SELECT s.rule_id, count(*), count(DISTINCT p.video_id), max(s.evaluated_at),"
        "       (array_agg(p.proposal_id ORDER BY p.created_at))[1], min(p.created_at)"
        " FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE p.status = 'pending' AND s.rule_id IS NOT NULL"
        "   AND NOT (s.rule_id = ANY(%s))"
        " GROUP BY s.rule_id ORDER BY count(*) DESC",
        (sorted(RULE_CLASS),)).fetchall()
    for rule_id, count, films, last_at, sample, oldest in unknown:
        if classify(str(rule_id)) != REQUIRED:
            continue
        title, reason, step = _words([str(rule_id)])
        groups.append(Issue(
            key="unknown:" + str(rule_id), kind=REQUIRED, title=title, reason=reason,
            next_step=step, count=int(count or 0), films=int(films or 0),
            oldest_days=_age_days(oldest, now), last_at=last_at,
            sample_proposal_id=str(sample) if sample else None,
            rule_ids=(str(rule_id),)))

    groups.extend(_undo_groups(conn, now))
    # Problems are shown without a cap: a limit that hides a stuck claim is worse
    # than a long list.
    return groups


def _undo_groups(conn, now: float) -> list[Issue]:
    """Undos that stopped part-way: the merge reads as reversed but is not."""
    try:
        rows = conn.execute(
            "SELECT count(*), count(DISTINCT alias), min(created_at),"
            "       (array_agg(alias ORDER BY created_at))[1]"
            " FROM performer_merge_journal"
            " WHERE undone_at IS NULL AND undo_report->>'complete' = 'false'").fetchall()
    except Exception:  # the journal is an optional part of older databases
        return []
    if not rows or not rows[0] or not int(rows[0][0] or 0):
        return []
    count, names, oldest, sample = rows[0]
    return [Issue(
        key="undo:unfinished", kind=REQUIRED,
        title="An undo of a performer merge did not finish",
        reason="The undo restored what it could and refused what a person changed "
               "since. It is not marked as done, so it can still be completed.",
        next_step="Retry the undo (tools/undo_performer_merge.py) and read its report.",
        count=int(count), films=int(names or 0), oldest_days=_age_days(oldest, now),
        sample_video_id=str(sample) if sample else None,
        rule_ids=())]


def waiting_total(conn) -> int:
    """Claims waiting for the world to change. Nobody has to act on these."""
    row = conn.execute(
        "SELECT count(*) FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE s.decision = 'defer' AND p.status = 'pending'").fetchone()
    return int(row[0] or 0) if row else 0


def unseen_total(conn) -> int:
    """Pending claims not yet evaluated by automation."""
    try:
        row = conn.execute(
            "SELECT count(*) FROM video_proposals p"
            " WHERE p.status = 'pending'"
            "   AND NOT EXISTS (SELECT 1 FROM automation_proposal_state s WHERE s.proposal_id = p.proposal_id)"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except (TypeError, ValueError, IndexError):
        return 0


def report(conn, *, hours: int = 168, limit: int = 20) -> dict[str, Any]:
    """Both answers at once: what must be looked at, and what may be looked at."""
    required = required_groups(conn, hours=hours, limit=limit)
    optional = optional_groups(conn, limit=limit)
    required_total = sum(issue.count for issue in required)
    return {
        "classifier": {"version": CLASSIFIER_VERSION,
                       "blocked_after_hours": BLOCKED_AFTER_HOURS},
        "required": {
            "groups": [issue.as_dict() for issue in required],
            "total": required_total,
            "films": sum(issue.films for issue in required),
            "needs_attention": bool(required),
        },
        "optional": {
            "groups": [issue.as_dict() for issue in optional],
            "total": sum(issue.count for issue in optional),
            "oldest_days": round(max((issue.oldest_days for issue in optional), default=0.0), 2),
        },
        "waiting": {"total": waiting_total(conn)},
        "unseen": {"total": unseen_total(conn)},
    }
