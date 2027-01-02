"""Turn the proposal queue into four decisions, and only four.

The queue is one table and one decision trail. What it lacked was a rule that
says what kind of attention a proposal deserves *before* a person looks at it:

``auto_apply``
    the claim is already true, or it is a published fact about a material the
    catalog has proven to be the same scene. Nothing a human must confirm, and
    nothing that overwrites an earlier decision.
``defer``
    no match, no data at the source, a source that is temporarily unavailable,
    nothing new since the last look. Waiting is the answer: this must never
    become work in a queue somebody has to clear.
``review``
    credible sources disagree, a merge is ambiguous, a claim would replace a
    manual edit, or the claim assigns a person to a film. A human decides.
``reject``
    the same claim was already rejected, the film no longer exists, or the claim
    is not a claim at all.

Three deliberate constraints:

* a person's identity is not assigned from an inference. Cast and name claims are
  ``human_only`` in the registry and end at ``review`` here, whatever the
  evidence says, because a wrong credit is worse than a waiting proposal. The one
  exception is a rule an operator must switch on first,
  ``auto_apply.confirmed_scene_credit``: a credit the provider itself published for
  the exact scene this film is proven to be, identified by the provider's own performer
  id resolving to one known catalogue person. It appends a name the catalogue already
  has, journals before/after for a selective revert, and never creates, merges,
  replaces or removes a person;
* the stale-audit gate: a rule that would lean on the stored lookalike audit
  refuses to decide while that audit no longer describes the catalog;
* every evaluation is remembered with the hash of its inputs and the version of
  the rule, so the same analysis is not repeated on every pass.

The engine is a plain function over a connection, not a rules interpreter: the
rules are the functions in this module, each with a stable id, a reason a person
can read, an on/off switch and a version that invalidates earlier outcomes.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Iterable

DECISION_AUTO_APPLY = "auto_apply"
DECISION_DEFER = "defer"
DECISION_REVIEW = "review"
DECISION_REJECT = "reject"
DECISIONS = (DECISION_AUTO_APPLY, DECISION_DEFER, DECISION_REVIEW, DECISION_REJECT)

OUTCOME_APPLIED = "applied"
OUTCOME_CLOSED = "closed"
OUTCOME_DEFERRED = "deferred"
OUTCOME_QUEUED = "queued_for_review"
OUTCOME_REJECTED = "rejected"
OUTCOME_REVERTED = "reverted"
OUTCOME_FAILED = "failed"
OUTCOMES = (OUTCOME_APPLIED, OUTCOME_CLOSED, OUTCOME_DEFERRED, OUTCOME_QUEUED,
            OUTCOME_REJECTED, OUTCOME_REVERTED, OUTCOME_FAILED)

# A deferral is not a failure; it waits, and waits longer each time it is
# repeated, so a source that is out of reach costs one query an hour, not one per
# pass.
DEFER_BACKOFF_BASE_SECONDS = 3600
DEFER_BACKOFF_MAX_SECONDS = 7 * 24 * 3600
AUTOMATION_RUN_LOCK_ID = 0x41485508
# A metadata provider (StashDB, ThePornDB) can be down for weeks and come back on its
# own, and a claim waiting for one is not in anybody's way: it keeps its place in the
# queue and the film stays watchable. So the ceiling for that wait is a month, while
# every other deferral keeps a week. The first attempts stay hourly, and a source that
# returns files its claims again - a changed payload is re-decided at once, whatever
# the timer says.
DEFER_BACKOFF_MAX_SECONDS_BY_RULE = {
    "defer.source_unavailable": 30 * 24 * 3600,
}
DEFAULT_BATCH = 200
MAX_BATCH = 1000


@dataclass(frozen=True)
class Rule:
    """One reason to decide, with the id, the wording and the switch it needs."""

    rule_id: str
    decision: str
    title: str
    reason: str
    version: int = 1
    default_enabled: bool = True
    audit_dependent: bool = False


RULES: tuple[Rule, ...] = (
    Rule("reject.unknown_video", DECISION_REJECT, "Claim about a film that is gone",
         "The film the claim was filed against no longer exists in the catalog, so "
         "there is nothing to write and nobody to ask."),
    Rule("reject.invalid_claim", DECISION_REJECT, "Claim without a claim",
         "The payload carries no performer, no name and no field to change. A row "
         "without a claim cannot be approved into anything."),
    Rule("reject.repeated_rejection", DECISION_REJECT, "Already rejected by a person",
         "A person rejected this exact claim for this film before. Filing it again "
         "must not reopen the question."),
    Rule("defer.source_unavailable", DECISION_DEFER, "Source temporarily unavailable",
         "The source reported that it could not answer (unavailable, rate limited or "
         "a retry time in the future). Waiting costs nothing; asking a person now "
         "would be work without an answer."),
    Rule("auto_apply.already_satisfied", DECISION_AUTO_APPLY, "Claim already true",
         "The film already holds the value this claim would write, allowing for "
         "formatting only. Approving it changes nothing, so it is closed instead of "
         "queueing."),
    Rule("auto_apply.formatting_only", DECISION_AUTO_APPLY, "Formatting-only difference",
         "The only difference between the claim and the stored value is spacing, "
         "case or punctuation. A deterministic cleanup, not a decision."),
    Rule("review.manual_override", DECISION_REVIEW, "Would replace a manual edit",
         "A person set this field by hand after the source was read. Automation does "
         "not overwrite manual data; the conflict is reported instead."),
    Rule("defer.stale_audit", DECISION_DEFER, "Gallery audit no longer describes the catalog",
         "The claim leans on the stored lookalike audit, and that audit was computed "
         "before galleries were built or changed. Using a stale result as proof of "
         "safety is not allowed, so the decision waits for a refreshed audit.",
         audit_dependent=True),
    Rule("auto_apply.published_metadata", DECISION_AUTO_APPLY, "Published metadata of the same material",
         "The claim comes from a catalogue record that the catalog has proven to be "
         "the same scene as this film, the field is empty, and the proposal was filed "
         "against the current revision. This is the published data of the material, "
         "not an inference about it."),
    Rule("auto_apply.canonical_credit_spelling", DECISION_AUTO_APPLY,
         "Canonical spelling of an existing credit",
         "An existing cast entry names a performer through a confirmed alias and can "
         "be rewritten to that performer's canonical spelling without adding a person "
         "or changing the film's cast. The correction is journaled and reversible."),
    Rule("auto_apply.confirmed_scene_credit", DECISION_AUTO_APPLY,
         "Credit the provider stated for this exact scene",
         "A confirmed fingerprint match proved this film is that scene, and the "
         "provider's own payload credits one person by its own id, which the "
         "catalogue knows as exactly one active performer. The name is not the "
         "evidence, the scene id is. Off until an operator switches it on.",
         default_enabled=False),
    Rule("defer.name_unknown_in_catalog", DECISION_DEFER, "Name the catalog does not know",
         "The claimed name answers to no performer and no approved alias. Nobody can "
         "decide this yet; the claim waits for the catalog to learn the name."),
    Rule("review.name_alias_confirmed", DECISION_REVIEW, "Name resolved through an approved alias",
         "The claim resolves to exactly one performer through an alias a person "
         "approved earlier. The name is known; attributing it to this film is still "
         "a person's decision."),
    Rule("review.name_ambiguous", DECISION_REVIEW, "Name answers to several performers",
         "The claimed name matches more than one catalog spelling, so writing either "
         "of them would be a guess."),
    Rule("review.identity_assignment", DECISION_REVIEW, "Assigns a person to a film",
         "Naming a performer on a film is an identity decision, kept for a person "
         "even when the evidence is strong. The rule records why it stopped here."),
    Rule("review.metadata_decision", DECISION_REVIEW, "Metadata change a person should read",
         "The change is not provably the published data of this exact material, and "
         "not already true. A person decides."),
    Rule("review.cast_conflict", DECISION_REVIEW, "Two sources disagree about the cast",
         "A duplicate merge found a cast that the surviving film's own names or a "
         "person's list do not match. The merge kept the existing cast and wrote "
         "nothing away; whether the duplicate's names belong is a person's call, so "
         "the conflict waits as one exception instead of being resolved silently."),
    Rule("review.unclassified", DECISION_REVIEW, "No rule covers this claim",
         "The claim matches no rule, which is a gap in the automation, not permission "
         "to act. It stays for a person until a rule describes it."),
    Rule("defer.rules_disabled", DECISION_DEFER, "Every rule that could decide this is off",
         "The rules that would have decided this claim are switched off by an operator. "
         "Nothing is written and nobody is asked: the claim waits with a backoff, so a "
         "switch really stops the work instead of moving it into a review queue."),
    # Not a rule the engine decides with: the recovery tool records its writes in
    # the same history, and this entry is what explains those rows to a reader.
    Rule("recovery.lost_cast", DECISION_REVIEW, "Cast recovered from a rebuild backup",
         "A name a historical rebuild dropped was added back by "
         "tools/report_lost_cast.py. The write is additive, skips names a person "
         "rejected and refuses films edited after the rebuild, and is listed here so "
         "the history has no unexplained rows.", default_enabled=False),
)

RULE_INDEX = {rule.rule_id: rule for rule in RULES}


def rule(rule_id: str) -> Rule:
    try:
        return RULE_INDEX[rule_id]
    except KeyError as exc:  # pragma: no cover - a typo in this module
        raise ValueError(f"Unknown automation rule: {rule_id!r}") from exc


# --------------------------------------------------------------------------- #
# Registry persistence
# --------------------------------------------------------------------------- #


def ensure_rules(conn, rule_ids: Iterable[str] | None = None) -> None:
    """Write the registry without touching an operator's on/off choice.

    A rule scope still needs every row to exist - the decision loop reads another
    rule's switch before it reaches its own - but it only rewrites the rows it was
    asked for, so an isolated pass leaves a foreign registry row untouched.
    """
    wanted = {str(rule_id) for rule_id in rule_ids} if rule_ids else None
    for entry in RULES:
        if wanted is not None and entry.rule_id not in wanted:
            conn.execute(
                "INSERT INTO automation_rules (rule_id, decision, title, reason,"
                " rule_version, enabled) VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (rule_id) DO NOTHING",
                (entry.rule_id, entry.decision, entry.title, entry.reason,
                 entry.version, entry.default_enabled),
            )
            continue
        conn.execute(
            "INSERT INTO automation_rules (rule_id, decision, title, reason, rule_version,"
            " enabled) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (rule_id) DO UPDATE SET decision = EXCLUDED.decision,"
            " title = EXCLUDED.title, reason = EXCLUDED.reason,"
            " rule_version = EXCLUDED.rule_version, updated_at = CURRENT_TIMESTAMP",
            (entry.rule_id, entry.decision, entry.title, entry.reason, entry.version,
             entry.default_enabled),
        )


def load_rules(conn) -> dict[str, dict[str, Any]]:
    """The registry as it is stored: enabled flags and versions, per rule."""
    rows = conn.execute(
        "SELECT rule_id, decision, rule_version, enabled, title, reason"
        " FROM automation_rules ORDER BY rule_id").fetchall()
    return {str(row[0]): {"rule_id": str(row[0]), "decision": str(row[1]),
                          "rule_version": int(row[2]), "enabled": bool(row[3]),
                          "title": row[4], "reason": row[5]} for row in rows}


def set_rule_enabled(conn, rule_id: str, enabled: bool) -> dict[str, Any]:
    """Switch one rule on or off; returns the stored state or ``found: False``.

    The registry is written first: a switch that arrives before any pass has run
    must still find its row, or the panel would report a rule as switched off while
    the next pass quietly restores the default.
    """
    entry = RULE_INDEX.get(str(rule_id))
    if entry is None:
        return {"found": False}
    ensure_rules(conn)
    cursor = conn.execute(
        "UPDATE automation_rules SET enabled = %s, updated_at = CURRENT_TIMESTAMP"
        " WHERE rule_id = %s", (bool(enabled), str(rule_id)))
    if not int(getattr(cursor, "rowcount", 0) or 0):
        return {"found": False}
    return {"found": True, "rule_id": str(rule_id), "enabled": bool(enabled),
            "decision": entry.decision, "title": entry.title}


# --------------------------------------------------------------------------- #
# Reading the claim
# --------------------------------------------------------------------------- #

PROPOSAL_COLUMNS = ("proposal_id", "kind", "video_id", "performer_id", "source",
                    "source_ref", "payload", "evidence", "confidence", "status",
                    "dedupe_key", "created_at", "updated_at", "decided_at", "decided_by",
                    "applied_at", "applied_by", "superseded_by")


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _as_record(row, columns: Iterable[str] = PROPOSAL_COLUMNS) -> dict[str, Any]:
    record = dict(zip(tuple(columns), row, strict=True))
    record["payload"] = _json(record.get("payload"))
    record["evidence"] = _json(record.get("evidence"))
    return record


def _payload_hash(record: dict[str, Any], rule_version: int) -> str:
    body = json.dumps({"payload": record.get("payload"), "evidence": record.get("evidence"),
                       "confidence": record.get("confidence"), "source": record.get("source"),
                       "source_ref": record.get("source_ref"), "rule_version": rule_version},
                      sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# What a pass asks before it evaluates anything: a proposal whose inputs are the
# ones the last conclusion was drawn from is not work. The fingerprint is computed
# by PostgreSQL on both sides - when the state row is written and when the queue is
# selected - so the two cannot drift apart the way two hand-written hashes do, and
# a rule whose version changed invalidates its earlier conclusions without touching
# a single state row.
def payload_fingerprint(alias: str = "p") -> str:
    """SQL for the fingerprint of one proposal's inputs."""
    return ("md5(coalesce({a}.payload::text, '') || '|' || coalesce({a}.evidence::text, '')"
            " || '|' || coalesce({a}.confidence::text, '') || '|'"
            " || coalesce({a}.source, '') || '|' || coalesce({a}.source_ref, ''))").format(a=alias)


# What makes an earlier conclusion out of date. A rule's *version* says the rule
# itself changed; a rule's *switch* says the operator stopped it from deciding, which
# invalidates every conclusion that rule drew just as thoroughly. The epoch is a
# deterministic hash of both, over the rules in a fixed order, so two different
# configurations cannot cancel out into the same number the way a sum can.
RULES_EPOCH_SQL = (
    "coalesce((SELECT ('x0' || left(md5(string_agg("
    "rule_id || ':' || rule_version::text || ':' || enabled::text, '|' ORDER BY rule_id"
    ")), 14))::bit(64)::bigint FROM automation_rules), 0)")


def _text_equal(left: Any, right: Any) -> bool:
    """Equal after the formatting a cleanup would apply anyway."""
    import re

    def normalize(value: Any) -> str:
        text = str(value if value is not None else "").casefold()
        return re.sub(r"[\s_\-–—.,;:/'\"]+", " ", text).strip()

    return normalize(left) == normalize(right)


def _cast_names(raw: Any) -> list[str]:
    from common.video_cast_proposals import _cast_names as parse

    return [str(name) for name in parse(raw)]


MOVIE_COLUMNS = ("id", "title", "performers", "studio", "date_released", "plot",
                 "duration", "source_text", "source_filename", "scene_match_source",
                 "scene_match_external_id")


def _movie(conn, video_id: str) -> dict[str, Any] | None:
    """The columns a rule reasons about, read once per proposal."""
    row = conn.execute(
        "SELECT " + ", ".join(MOVIE_COLUMNS) + " FROM videos WHERE id = %s",
        (str(video_id),)).fetchone()
    if row is None:
        return None
    return dict(zip(MOVIE_COLUMNS, row))


def _video_exists(conn, video_id: str) -> bool:
    return conn.execute("SELECT 1 FROM videos WHERE id = %s",
                        (str(video_id),)).fetchone() is not None


def _claim_present(record: dict[str, Any]) -> bool:
    kind = str(record.get("kind") or "")
    payload = record.get("payload") or {}
    if kind == "cast":
        return bool(record.get("performer_id")) or bool(
            str(payload.get("performer_name") or "").strip())
    if kind == "performer_name":
        return bool(str(payload.get("candidate") or payload.get("normalized") or "").strip())
    if kind == "metadata":
        changes = payload.get("changes") or {}
        return bool(changes) or bool(payload.get("reset_fields"))
    return bool(payload)


def _already_rejected(conn, record: dict[str, Any]) -> bool:
    row = conn.execute(
        "SELECT decided_by FROM video_proposals WHERE dedupe_key = %s AND status = 'rejected'"
        " AND proposal_id <> %s ORDER BY updated_at DESC LIMIT 1",
        (str(record.get("dedupe_key")), str(record.get("proposal_id")))).fetchone()
    if row is not None:
        # A rejection by a person covers the claim; an automatic rejection of the same
        # claim is already recorded and does not need a second decision.
        if not str(row[0] or "").startswith("automation:"):
            return True
    # The same claim, spelled differently by a later run of the same source, is the
    # same question - and the answer a person gave still holds. Rows filed before the
    # queue compared spelling are covered by this too, without rewriting their keys.
    from common.proposals import rejected_claim
    return rejected_claim(
        conn, kind=str(record.get("kind") or ""),
        video_id=record.get("video_id"), performer_id=record.get("performer_id"),
        payload=record.get("payload") or {},
    ) is not None


def _source_unavailable(record: dict[str, Any], now: float) -> dict[str, Any] | None:
    evidence = record.get("evidence") or {}
    for flag in ("provider_unavailable", "source_unavailable", "rate_limited"):
        if evidence.get(flag):
            return {"flag": flag, "detail": evidence.get(flag)}
    outcome = str(evidence.get("outcome") or "").lower()
    if outcome in ("error", "unavailable", "timeout", "rate_limited"):
        return {"flag": "outcome", "detail": outcome}
    retry = evidence.get("retry_after") or evidence.get("next_attempt_at")
    if retry:
        try:
            if float(retry) > now:
                return {"flag": "retry_after", "detail": retry}
        except (TypeError, ValueError):
            return {"flag": "retry_after", "detail": retry}
    return None


def _satisfied_cast(conn, record: dict[str, Any], movie: dict[str, Any], *,
                    answers_fn=None) -> dict[str, Any] | None:
    from common.video_cast_proposals import _catalog_name

    payload = record.get("payload") or {}
    name = _catalog_name(conn, record.get("performer_id"),
                         payload.get("performer_name") or "")
    if name is None:
        claims = (answers_fn(conn, record) if answers_fn is not None
                  else _name_answers(conn, record))
        if len(claims) != 1:
            return None
        name = claims[0]
    present = {_flatten(existing) for existing in _cast_names(movie.get("performers"))}
    if _flatten(name) in present:
        return {"performer_name": name}
    return None


def _flatten(value: Any) -> str:
    """Compare names with the catalogue's one normalization."""
    from common.performer_catalog import normalize_name

    return normalize_name(str(value or ""))


#: How a name is normalized for comparison. One definition, because the queue
#: predicate in :func:`run` has to ask exactly the question this lookup answers - and
#: the answer must not depend on whether Python or PostgreSQL did the folding.
NAME_NORMALIZED_SQL = (
    "regexp_replace(public.unaccent('public.unaccent'::regdictionary, lower({})),"
    " '[^[:alnum:]]', '', 'g')")


def catalog_name_matches_sql(column: str, name_sql: str) -> str:
    """Whether a catalog ``column`` holds the name in ``name_sql``, folded the same way."""
    return f"{NAME_NORMALIZED_SQL.format(column)} = {NAME_NORMALIZED_SQL.format(name_sql)}"


def name_candidate(record: dict[str, Any]) -> str:
    """The name a claim is waiting for, spelled as the claim spells it."""
    payload = record.get("payload") or {}
    return str(payload.get("candidate") or payload.get("normalized")
               or payload.get("performer_name") or "").strip()


def _name_answers(conn, record: dict[str, Any]) -> list[str]:
    """The catalog spellings one name claim resolves to (through approved aliases).

    The answer is the whole point of the rule: no spelling means the catalog does
    not know the name yet, one spelling means somebody still has to say yes, and
    several spellings mean writing either would be a guess - so the candidates are
    returned rather than hidden.
    """
    from common.performer_alias_names import alias_map, canonical_names

    performer_id = record.get("performer_id")
    if performer_id:
        row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s",
                           (str(performer_id),)).fetchone()
        return [str(row[0]).strip()] if row and str(row[0]).strip() else []
    # ``performer_name`` is the last resort: a cast claim that arrived without a
    # catalogue id still names somebody, and the name is what the catalog can know.
    candidate = name_candidate(record)
    normalized = _flatten(candidate)
    if not normalized:
        return []
    # The catalogue name is matched with the SQL folding on both sides; the alias
    # table stores the Python normalization, so it is compared with that value.
    # The queue predicate in run() asks these same two questions.
    rows = conn.execute(
        "SELECT DISTINCT c.name FROM performer_catalog AS c"
        f" WHERE {catalog_name_matches_sql('c.name', '%s')}"
        " UNION"
        " SELECT DISTINCT c.name FROM performer_catalog_aliases AS a"
        " JOIN performer_catalog AS c ON c.id = a.performer_id"
        " WHERE a.approved AND a.normalized = %s",
        (candidate, normalized),
    ).fetchall()
    names = canonical_names(sorted({str(row[0]).strip() for row in rows
                                    if str(row[0] or "").strip()}), alias_map(conn))
    return sorted(names)


def _satisfied_metadata(conn, record: dict[str, Any], movie: dict[str, Any]) -> dict[str, Any] | None:
    from common.video_metadata import (MetadataValidationError, load_metadata_state,
                                       resolve_metadata, validate_override_patch)

    payload = record.get("payload") or {}
    try:
        normalized, resets = validate_override_patch(payload.get("changes") or {},
                                                     payload.get("reset_fields") or ())
    except MetadataValidationError:
        return None
    if not normalized and not resets:
        return None
    state = load_metadata_state(conn, str(record.get("video_id")))
    if state is None:
        return None
    current = state["metadata"]
    next_overrides = dict(state["overrides"])
    next_overrides.update(normalized)
    for field in resets:
        next_overrides.pop(field, None)
    after = resolve_metadata(state["source"], next_overrides)
    fields = {field: {"before": current.get(field), "after": after.get(field)}
              for field in (*normalized.keys(), *resets)}
    if all(_text_equal(entry["before"], entry["after"]) for entry in fields.values()):
        return {"fields": fields, "revision": int(state["revision"])}
    return None


def _manual_override_fields(conn, video_id: str) -> set[str]:
    row = conn.execute(
        "SELECT fields FROM video_metadata_overrides WHERE video_id = %s",
        (str(video_id),)).fetchone()
    if row is None:
        return set()
    return {str(field) for field in (_json(row[0]) or {})}


def _proven_material(conn, record: dict[str, Any], movie: dict[str, Any]) -> dict[str, Any] | None:
    """Whether this claim describes the same material the catalog already knows.

    A claim carries the proof its source had: a scene id, or a relation computed
    between the two rows. Anything less - a similar title, a nearby fingerprint -
    is not proof and is reported instead.
    """
    from common.material_relation import IDENTICAL, classify

    payload = record.get("payload") or {}
    evidence = record.get("evidence") or {}
    relation = str(evidence.get("relation") or payload.get("relation") or "").lower()
    if relation and relation != IDENTICAL:
        return None
    if relation == IDENTICAL:
        return {"relation": IDENTICAL, "reason": str(evidence.get("relation_reason") or "evidence")}
    source_scene = str(evidence.get("scene_match_source") or payload.get("scene_match_source")
                       or "").strip()
    source_id = str(evidence.get("scene_match_external_id")
                    or payload.get("scene_match_external_id") or "").strip()
    if source_scene and source_id:
        film_scene = (movie.get("scene_match_source"), movie.get("scene_match_external_id"))
        if tuple(str(part or "") for part in film_scene) == (source_scene, source_id):
            return {"relation": IDENTICAL, "reason": "same_scene_id"}
    referenced = str(evidence.get("identical_video_id") or payload.get("identical_video_id") or "")
    if referenced:
        other = conn.execute(
            "SELECT id, duration, title, source_text, source_filename, scene_match_source,"
            " scene_match_external_id FROM videos WHERE id = %s", (referenced,)).fetchone()
        film = conn.execute(
            "SELECT id, duration, title, source_text, source_filename, scene_match_source,"
            " scene_match_external_id FROM videos WHERE id = %s",
            (str(record.get("video_id")),)).fetchone()
        if other is not None and film is not None:
            columns = ("id", "duration", "title", "source_text", "source_filename",
                       "scene_match_source", "scene_match_external_id")
            verdict = classify(dict(zip(columns, film)), dict(zip(columns, other)))
            if verdict["relation"] == IDENTICAL:
                return {"relation": IDENTICAL, "reason": verdict["reason"]}
    return None


def _manual_removal(conn, record: dict[str, Any], movie: dict[str, Any]) -> bool:
    """A person took this name off this film after it was claimed.

    The last word has to come from the last edit that said anything about the cast.
    ``record_metadata_change`` journals only the fields that moved, so an audit row for a
    later title or tag fix carries no ``performers`` entry at all: reading simply the newest
    row would let an unrelated edit retire a person's decision about the cast, and the next
    pass would put the deleted name back.
    """
    payload = record.get("payload") or {}
    name = _flatten(payload.get("performer_name") or payload.get("candidate")
                    or payload.get("normalized") or "")
    if not name:
        return False
    row = conn.execute(
        "SELECT changes FROM admin_audit_events WHERE object_type = 'video'"
        " AND object_id = %s AND event_type = 'metadata_update'"
        " AND changes -> 'performers' IS NOT NULL"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (str(record.get("video_id")),)).fetchone()
    if row is None:
        return False
    changes = _json(row[0])
    performers = changes.get("performers") or {}
    if not isinstance(performers, dict):
        return False
    before = {_flatten(item) for item in _cast_names(performers.get("before"))}
    after = {_flatten(item) for item in _cast_names(performers.get("after"))}
    return name in before and name not in after


# --------------------------------------------------------------------------- #
# Evaluation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Evaluation:
    rule_id: str
    decision: str
    reason: str
    details: dict[str, Any]

    @property
    def audit_dependent(self) -> bool:
        return rule(self.rule_id).audit_dependent


def _audit_is_stale(conn) -> dict[str, Any]:
    from common.performer_lookalikes import audit_freshness

    try:
        return audit_freshness(conn)
    except Exception:  # an unreadable audit is not proof of anything
        return {"audit_is_stale": True, "reason": "unreadable"}


def _leans_on_audit(record: dict[str, Any]) -> bool:
    """Whether this claim is a decision the stored lookalike audit feeds."""
    evidence = record.get("evidence") or {}
    blob = " ".join(str(value) for value in (record.get("source"), evidence.get("from"),
                                             evidence.get("basis"), evidence.get("policy")))
    return any(word in blob.lower() for word in ("audit", "lookalike", "exclusion"))


def _decide(rule_id: str, details: dict[str, Any] | None = None) -> Evaluation:
    """One evaluation, built from the registry entry so the wording cannot drift."""
    entry = rule(rule_id)
    return Evaluation(rule_id=entry.rule_id, decision=entry.decision,
                      reason=entry.title, details=dict(details or {}))


def _reject_if_unusable(conn, record: dict[str, Any], enabled: set[str]) -> Evaluation | None:
    """The three ways a row cannot be a claim at all."""
    video_id = str(record.get("video_id") or "")
    if not video_id:
        return _decide("reject.invalid_claim", {"problem": "no_film"})
    if _movie(conn, video_id) is None:
        return _decide("reject.unknown_video", {"video_id": video_id})
    if not _claim_present(record):
        return _decide("reject.invalid_claim",
                       {"problem": "empty_payload", "kind": record.get("kind")})
    if _already_rejected(conn, record):
        return _decide("reject.repeated_rejection",
                       {"dedupe_key": record.get("dedupe_key")})
    return None


def _defer_if_source_silent(record: dict[str, Any], now: float,
                            enabled: set[str]) -> Evaluation | None:
    """A source that could not answer is a reason to wait, not to ask a person."""
    unavailable = _source_unavailable(record, now)
    if unavailable and "defer.source_unavailable" in enabled:
        return _decide("defer.source_unavailable", unavailable)
    return None


def _defer_if_audit_stale(conn, record: dict[str, Any],
                          enabled: set[str]) -> Evaluation | None:
    """A claim leaning on the stored audit may not use a stale result as proof."""
    if "defer.stale_audit" not in enabled or not _leans_on_audit(record):
        return None
    freshness = _audit_is_stale(conn)
    if freshness.get("audit_is_stale"):
        return _decide("defer.stale_audit", freshness)
    return None


def _evaluate_metadata(conn, record: dict[str, Any], movie: dict[str, Any],
                       enabled: set[str]) -> Evaluation | None:
    """Metadata: close what is already true, fill only empty fields of proof."""
    satisfied = _satisfied_metadata(conn, record, movie)
    if satisfied and "auto_apply.already_satisfied" in enabled:
        rule_id = ("auto_apply.formatting_only" if "auto_apply.formatting_only" in enabled
                   else "auto_apply.already_satisfied")
        return _decide(rule_id, satisfied)
    payload = record.get("payload") or {}
    changed = {str(field) for field in (payload.get("changes") or {})}
    overridden = changed & _manual_override_fields(conn, str(record.get("video_id")))
    if overridden and "review.manual_override" in enabled:
        return _decide("review.manual_override", {"fields": sorted(overridden),
                                                  "conflict": True})
    proven = _proven_material(conn, record, movie)
    if proven and "auto_apply.published_metadata" in enabled:
        empty_only = _only_fills_empty_fields(conn, record)
        if empty_only.get("ok"):
            return _decide("auto_apply.published_metadata", {**proven, **empty_only["details"]})
    if "review.metadata_decision" in enabled:
        return _decide("review.metadata_decision",
                       {"relation": (record.get("evidence") or {}).get("relation")})
    return None


def _batch_fetch_by_id(conn, performer_ids: list[str]) -> dict[str, list[str]]:
    by_id: dict[str, list[str]] = {}
    if not performer_ids:
        return by_id
    for pid, pname in conn.execute(
        "SELECT id, name FROM performer_catalog WHERE id = ANY(%s)",
        (performer_ids,),
    ).fetchall():
        cleaned = str(pname or "").strip()
        by_id[str(pid)] = [cleaned] if cleaned else []
    return by_id


def _batch_fetch_candidates(conn, candidates: list[str]):
    from common.performer_alias_names import alias_map

    folded_by_cand: dict[str, str] = {}
    catalog_by_folded: dict[str, set[str]] = {}
    alias_by_norm: dict[str, set[str]] = {}
    aliases = alias_map(conn) if candidates else {}
    if not candidates:
        return folded_by_cand, catalog_by_folded, alias_by_norm, aliases

    folded_expr = NAME_NORMALIZED_SQL.format("x")
    for cand, folded in conn.execute(
        f"SELECT x, {folded_expr} FROM unnest(%s::text[]) AS x",
        (candidates,),
    ).fetchall():
        folded_by_cand[str(cand)] = str(folded or "")

    unique_folded = sorted({v for v in folded_by_cand.values() if v})
    if unique_folded:
        cat_expr = NAME_NORMALIZED_SQL.format("c.name")
        for folded, cname in conn.execute(
            f"SELECT {cat_expr}, c.name FROM performer_catalog AS c WHERE {cat_expr} = ANY(%s)",
            (unique_folded,),
        ).fetchall():
            cleaned = str(cname or "").strip()
            if cleaned:
                catalog_by_folded.setdefault(str(folded), set()).add(cleaned)

    unique_norms = sorted({_flatten(c) for c in candidates if _flatten(c)})
    if unique_norms:
        for norm, cname in conn.execute(
            "SELECT a.normalized, c.name FROM performer_catalog_aliases AS a"
            " JOIN performer_catalog AS c ON c.id = a.performer_id"
            " WHERE a.approved AND a.normalized = ANY(%s)",
            (unique_norms,),
        ).fetchall():
            cleaned = str(cname or "").strip()
            if cleaned:
                alias_by_norm.setdefault(str(norm), set()).add(cleaned)
    return folded_by_cand, catalog_by_folded, alias_by_norm, aliases


def _batch_name_answers(conn, records: list[dict[str, Any]]) -> dict[tuple[str, str], list[str]]:
    """Resolve _name_answers for a batch of records with at most one catalog scan."""
    from common.performer_alias_names import canonical_names

    if not records:
        return {}
    performer_ids = sorted({str(r["performer_id"]) for r in records if r.get("performer_id")})
    candidates = sorted({
        name_candidate(r) for r in records
        if not r.get("performer_id") and name_candidate(r) and _flatten(name_candidate(r))
    })
    by_id = _batch_fetch_by_id(conn, performer_ids)
    folded_by_cand, catalog_by_folded, alias_by_norm, aliases = _batch_fetch_candidates(conn, candidates)

    resolved: dict[tuple[str, str], list[str]] = {}
    for rec in records:
        pid = rec.get("performer_id")
        if pid:
            key = ("id", str(pid))
            resolved.setdefault(key, list(by_id.get(str(pid), [])))
            continue
        cand = name_candidate(rec)
        norm = _flatten(cand)
        key = ("cand", cand)
        if key in resolved:
            continue
        if not norm:
            resolved[key] = []
            continue
        folded = folded_by_cand.get(cand, "")
        raw_names = sorted(catalog_by_folded.get(folded, set()) | alias_by_norm.get(norm, set()))
        resolved[key] = sorted(canonical_names(raw_names, aliases))
    return resolved


def _woken_defer_proposal_ids(conn, current: float) -> list[str]:
    """Return due defer.name_unknown_in_catalog proposal IDs whose name now exists."""
    due_rows = conn.execute(
        "SELECT s.proposal_id,"
        "       coalesce(s.details->>'candidate_name', ''),"
        "       coalesce(nullif(s.details->>'candidate_normalized', ''), '')"
        " FROM automation_proposal_state s"
        " JOIN video_proposals p ON p.proposal_id = s.proposal_id"
        " WHERE p.status = 'pending'"
        "   AND s.decision = 'defer'"
        "   AND s.rule_id = 'defer.name_unknown_in_catalog'"
        "   AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= to_timestamp(%s))"
        "   AND coalesce(s.details->>'candidate_name', '') <> ''",
        (current,),
    ).fetchall()
    if not due_rows:
        return []

    candidates = sorted({str(row[1]) for row in due_rows if str(row[1] or "")})
    folded_expr = NAME_NORMALIZED_SQL.format("x")
    folded_by_cand: dict[str, str] = {}
    if candidates:
        for cand, folded in conn.execute(
            f"SELECT x, {folded_expr} FROM unnest(%s::text[]) AS x",
            (candidates,),
        ).fetchall():
            folded_by_cand[str(cand)] = str(folded or "")

    unique_folded = sorted({v for v in folded_by_cand.values() if v})
    known_folded: set[str] = set()
    if unique_folded:
        cat_expr = NAME_NORMALIZED_SQL.format("c.name")
        known_folded = {
            str(r[0]) for r in conn.execute(
                f"SELECT DISTINCT {cat_expr} FROM performer_catalog c WHERE {cat_expr} = ANY(%s)",
                (unique_folded,),
            ).fetchall()
        }

    unique_norms = sorted({
        (str(norm) if str(norm or "") else _flatten(str(cand)))
        for _, cand, norm in due_rows
        if (str(norm or "") or _flatten(str(cand)))
    })
    known_norms: set[str] = set()
    if unique_norms:
        known_norms = {
            str(r[0]) for r in conn.execute(
                "SELECT DISTINCT a.normalized FROM performer_catalog_aliases a"
                " WHERE a.approved AND a.normalized = ANY(%s)",
                (unique_norms,),
            ).fetchall()
        }

    woken: list[str] = []
    for pid, cand, norm in due_rows:
        cand_s = str(cand or "")
        norm_s = str(norm or "") or _flatten(cand_s)
        if folded_by_cand.get(cand_s, "") in known_folded or norm_s in known_norms:
            woken.append(str(pid))
    return woken


def _memoized_answers_fn(answers_fn):
    if answers_fn is not None:
        return answers_fn
    memo: dict[tuple[str, str], list[str]] = {}

    def _lookup(c, rec):
        key = ("id", str(rec["performer_id"])) if rec.get("performer_id") else ("cand", name_candidate(rec))
        if key not in memo:
            memo[key] = _name_answers(c, rec)
        return memo[key]

    return _lookup


def _confirmed_scene_credit(conn, record: dict[str, Any],
                            answers: list[str]) -> dict[str, Any] | None:
    """The one identity an ``auto_apply`` may write: a credit the provider stated.

    Not a name match. The film must still be linked to the exact scene the claim
    cites, the scene's payload must carry the provider's own id for this person, and
    that id must resolve to one active catalogue row whose spelling the claim
    repeats. Anything weaker - a title match, an id the catalogue does not know, two
    rows for one id, a hand-set cast - abstains and the claim stays a person's call.
    """
    from common.scene_credits import credit_claim_is_deterministic

    if str(record.get("kind") or "") != "cast" or len(answers) != 1:
        return None
    if "performers" in _manual_override_fields(conn, str(record.get("video_id") or "")):
        return None
    return credit_claim_is_deterministic(conn, record, answers[0])


def _scene_credit_evaluation(conn, record: dict[str, Any], answers: list[str],
                             enabled: set[str]) -> Evaluation | None:
    """The operator-switched exception, or nothing at all when it does not hold."""
    if "auto_apply.confirmed_scene_credit" not in enabled:
        return None
    credit = _confirmed_scene_credit(conn, record, answers)
    return _decide("auto_apply.confirmed_scene_credit", credit) if credit else None


def _evaluate_name(conn, record: dict[str, Any], movie: dict[str, Any],
                   enabled: set[str], *, answers_fn=None) -> Evaluation | None:
    """Names: close what is true, wait for what is unknown, ask about the rest."""
    lookup = _memoized_answers_fn(answers_fn)
    satisfied = _satisfied_cast(conn, record, movie, answers_fn=lookup)
    if satisfied and "auto_apply.already_satisfied" in enabled:
        return _decide("auto_apply.already_satisfied", satisfied)
    if _manual_removal(conn, record, movie) and "review.manual_override" in enabled:
        return _decide("review.manual_override", {"conflict": True, "removed_by_hand": True})
    answers = lookup(conn, record)
    if not answers:
        if "defer.name_unknown_in_catalog" in enabled:
            return _decide("defer.name_unknown_in_catalog", {"claim": _claim_text(record)})
        return None
    if len(answers) > 1:
        if "review.name_ambiguous" in enabled:
            return _decide("review.name_ambiguous", {"candidates": answers,
                                                     "conflict": True})
        return None
    evidence = record.get("evidence") or {}
    if evidence.get("resolved_by_alias") and "review.name_alias_confirmed" in enabled:
        return _decide("review.name_alias_confirmed", {"performer_name": answers[0]})
    credit = _scene_credit_evaluation(conn, record, answers, enabled)
    if credit is not None:
        return credit
    if "review.identity_assignment" in enabled:
        return _decide("review.identity_assignment", {"performer_name": answers[0]})
    return None


NAME_KINDS = ("cast", "performer_name", "alias")


def _evaluate_cast_conflict(record: dict[str, Any],
                            enabled: set[str]) -> Evaluation | None:
    """One duplicate merge that could not reconcile two casts, for a person."""
    if "review.cast_conflict" not in enabled:
        return None
    payload = record.get("payload") or {}
    return _decide("review.cast_conflict",
                   {"reason": payload.get("reason"),
                    "reasons": list(payload.get("reasons") or []),
                    "withheld": list(payload.get("withheld") or []),
                    "duplicates": len(payload.get("candidate_cast") or []),
                    "keepers": len(payload.get("keeper_cast") or []),
                    "conflict": "true"})


def evaluate(conn, record: dict[str, Any], *, rules: dict[str, dict[str, Any]],
             now: float | None = None, answers_fn=None) -> Evaluation:
    """Decide what kind of attention one pending proposal deserves.

    The order is the contract: a row that cannot be a claim is rejected first, a
    silent source and a stale audit defer next, and only then does the claim's own
    kind matter. Every branch answers with a registry rule, so an operator can read
    the reason and switch the rule off.
    """
    current = float(now) if now is not None else time.time()
    enabled = {rule_id for rule_id, state in rules.items() if state.get("enabled")}
    for early in (_reject_if_unusable(conn, record, enabled),
                  _defer_if_source_silent(record, current, enabled),
                  _defer_if_audit_stale(conn, record, enabled)):
        if early is not None:
            return early
    kind = str(record.get("kind") or "")
    video_id = str(record.get("video_id") or "")
    movie = _movie(conn, video_id)
    if movie is None:  # the film vanished between the two reads
        return _decide("reject.unknown_video", {"video_id": video_id})
    if kind in NAME_KINDS:
        verdict = _evaluate_name(conn, record, movie, enabled, answers_fn=answers_fn)
    elif kind == "metadata":
        verdict = _evaluate_metadata(conn, record, movie, enabled)
    elif kind == "duplicate_cast":
        verdict = _evaluate_cast_conflict(record, enabled)
    else:
        verdict = None
    if verdict is not None:
        return verdict
    # A claim has to land somewhere. Asking a person is the default, but an
    # operator who switched that off must get what the switch promises: no queue
    # for a person, so the claim waits on a backoff instead.
    if "review.unclassified" in enabled:
        return _decide("review.unclassified", {"kind": kind})
    return _decide("defer.rules_disabled", {"kind": kind})

def _claim_text(record: dict[str, Any]) -> str:
    payload = record.get("payload") or {}
    return str(payload.get("candidate") or payload.get("normalized")
               or payload.get("performer_name") or "").strip()


def _only_fills_empty_fields(conn, record: dict[str, Any]) -> dict[str, Any]:
    """AUTO_APPLY may fill an empty field, never replace a value somebody chose."""
    from common.video_metadata import (MetadataValidationError, load_metadata_state,
                                       resolve_metadata, validate_override_patch)

    payload = record.get("payload") or {}
    try:
        normalized, resets = validate_override_patch(payload.get("changes") or {},
                                                     payload.get("reset_fields") or ())
    except MetadataValidationError as exc:
        return {"ok": False, "details": {"problem": str(exc)}}
    if resets:
        return {"ok": False, "details": {"problem": "reset_clears_a_value"}}
    state = load_metadata_state(conn, str(record.get("video_id")))
    if state is None:
        return {"ok": False, "details": {"problem": "unknown_video"}}
    expected = payload.get("expected_revision")
    if not isinstance(expected, int) or int(expected) != int(state["revision"]):
        return {"ok": False, "details": {"problem": "stale_revision",
                                         "revision": int(state["revision"])}}
    current = state["metadata"]
    next_overrides = dict(state["overrides"])
    next_overrides.update(normalized)
    after = resolve_metadata(state["source"], next_overrides)
    filled, replaced = [], []
    for field in normalized:
        before = current.get(field)
        if before in (None, "", [], {}):
            filled.append(field)
        elif not _text_equal(before, after.get(field)):
            replaced.append(field)
    if replaced:
        return {"ok": False, "details": {"problem": "replaces_a_value",
                                         "fields": sorted(replaced)}}
    return {"ok": True, "details": {"filled_fields": sorted(filled),
                                    "revision": int(state["revision"])}}


# --------------------------------------------------------------------------- #
# Running the rules
# --------------------------------------------------------------------------- #


def names_marker(conn) -> str:
    """What the catalog currently knows about names, as one comparable value.

    A claim waiting for a name can only change its answer when the catalog learns
    something: a performer row, an alias, or an approved spelling of one. Retrying it on a timer while nothing
    changed re-evaluates the same claim to the same conclusion, pass after pass -
    the most expensive kind of "no news". This marker moves when a name arrives, so
    the queue can skip the claim until then.
    """
    row = conn.execute(
        "SELECT (SELECT count(*)::text || ':' || coalesce(sum(hashtext(lower(name))), 0)"
        "               FROM performer_catalog)"
        "    || '/' ||"
        "       (SELECT count(*)::text || ':' || coalesce(sum(hashtext(lower(alias))), 0)"
        "               FROM performer_aliases)"
        "    || '/' ||"
        "       (SELECT count(*)::text || ':' || coalesce(sum(hashtext(lower(alias))), 0)"
        "               FROM performer_catalog_aliases WHERE approved)").fetchone()
    return str(row[0]) if row else ""


def _defer_seconds(count: int, rule_id: str | None = None) -> int:
    """How long to wait before asking again, doubling from an hour to a ceiling.

    The ceiling depends on the rule: a source that is out of reach is asked once a
    month, everything else once a week.
    """
    ceiling = DEFER_BACKOFF_MAX_SECONDS_BY_RULE.get(str(rule_id or ""),
                                                    DEFER_BACKOFF_MAX_SECONDS)
    step = max(0, min(int(count), 20))
    return min(DEFER_BACKOFF_BASE_SECONDS * (2 ** step), ceiling)


def _settled_conclusion(conn, record: dict[str, Any], rule_version: int, now: float,
                        rule_id: str | None = None) -> str | None:
    """The stored conclusion, when the same inputs still reach it - else ``None``.

    A changed claim is evaluated again immediately. An unchanged one is not,
    except when the rule that would answer it is no longer the rule that answered
    it - a switch flipped, so the stored conclusion describes a rule that is not
    deciding any more - and except a deferral whose retry came due: waiting is a
    decision with a time on it, so it is revisited on that schedule rather than on
    every pass.

    The answer is the stored decision rather than a yes/no flag because "nothing was
    written" is a different finding for a claim that is waiting, refused, or already
    settled on a person: a report that folded the three together could not say what a
    rule change would actually release.
    """
    row = conn.execute(
        "SELECT rule_id, decision, evaluated_hash, next_attempt_at"
        " FROM automation_proposal_state WHERE proposal_id = %s",
        (str(record.get("proposal_id")),)).fetchone()
    if row is None:
        return None
    if rule_id is not None and str(row[0]) != str(rule_id):
        return None
    if str(row[2]) != _payload_hash(record, rule_version):
        return None
    if str(row[1]) == DECISION_DEFER:
        due = _seconds(row[3])
        if due is None or due <= now:
            return None
    return str(row[1])


def _seconds(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return value.timestamp()
    except AttributeError:
        return None


def _record_state(conn, record: dict[str, Any], evaluation: Evaluation,
                  rule_version: int, *, defer_count: int, next_attempt_at: int | None,
                  details: dict[str, Any] | None = None) -> None:
    """Remember the conclusion and the inputs it was drawn from.

    The row is inserted from the proposal itself, so the fingerprint and the rules
    epoch are the database's own values rather than a copy that could disagree with
    them by the time the queue is selected again.
    """
    retry_sql = "NULL" if not next_attempt_at else \
        "CURRENT_TIMESTAMP + make_interval(secs => %s)"
    params: list = [str(record.get("proposal_id")), evaluation.rule_id, evaluation.decision,
                    _payload_hash(record, rule_version), int(defer_count)]
    if next_attempt_at:
        params.append(int(next_attempt_at))
    params.extend([json.dumps({**evaluation.details, **(details or {})}, default=str),
                   str(record.get("proposal_id"))])
    conn.execute(
        "INSERT INTO automation_proposal_state (proposal_id, rule_id, decision,"
        " evaluated_hash, payload_hash, rules_epoch, evaluated_at, defer_count,"
        " next_attempt_at, details)"
        f" SELECT %s, %s, %s, %s, {payload_fingerprint('p')}, {RULES_EPOCH_SQL},"
        f" CURRENT_TIMESTAMP, %s, {retry_sql}, %s::jsonb"
        " FROM video_proposals p WHERE p.proposal_id = %s"
        " ON CONFLICT (proposal_id) DO UPDATE SET rule_id = EXCLUDED.rule_id,"
        " decision = EXCLUDED.decision, evaluated_hash = EXCLUDED.evaluated_hash,"
        " payload_hash = EXCLUDED.payload_hash, rules_epoch = EXCLUDED.rules_epoch,"
        " evaluated_at = CURRENT_TIMESTAMP, defer_count = EXCLUDED.defer_count,"
        " next_attempt_at = EXCLUDED.next_attempt_at, details = EXCLUDED.details",
        tuple(params),
    )


def _refresh_state_inputs(conn, record: dict[str, Any]) -> None:
    """Record that the stored conclusion really was drawn from today's inputs.

    A row selected only because a rule version moved is evaluated and found
    unchanged; without this its state would keep the old epoch and be selected
    again on every pass, which is the repeated work this whole mechanism exists to
    avoid.
    """
    conn.execute(
        "UPDATE automation_proposal_state s SET payload_hash = " + payload_fingerprint("p")
        + f", rules_epoch = {RULES_EPOCH_SQL}"
        + " FROM video_proposals p WHERE p.proposal_id = s.proposal_id"
        + " AND s.proposal_id = %s",
        (str(record.get("proposal_id")),),
    )


def _record_decision(conn, record: dict[str, Any], evaluation: Evaluation, *,
                     rule_version: int, outcome: str, changed: bool, actor: str,
                     details: dict[str, Any] | None = None,
                     cast_before: list[str] | None = None,
                     cast_after: list[str] | None = None,
                     reason: str | None = None) -> int:
    cast_first = bool(cast_before is not None and cast_after is not None
                      and not cast_before and cast_after)
    cast_widened = bool(cast_before is not None and cast_after is not None
                        and cast_before and len(cast_after) > len(cast_before))
    row = conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version,"
        " decision, outcome, reason, changed, cast_first, cast_widened, details, actor)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)"
        " RETURNING decision_id",
        (str(record.get("proposal_id")), record.get("video_id"), str(record.get("kind") or ""),
         evaluation.rule_id, int(rule_version), evaluation.decision, outcome,
         reason or evaluation.reason, bool(changed), cast_first, cast_widened,
         json.dumps({**evaluation.details, **(details or {})}, default=str), str(actor)),
    ).fetchone()
    return int(row[0])


def _apply(conn, record: dict[str, Any], evaluation: Evaluation, *,
           actor: str, rule_version: int) -> dict[str, Any]:
    """Approve and write one claim, in the caller's transaction."""
    from common.proposals import apply_proposal, decide_proposal

    stamp = f"{actor}:{evaluation.rule_id}"
    cast_before = _cast_names(record.get("_cast_before"))
    decided = decide_proposal(conn, str(record["proposal_id"]), status="approved", actor=stamp,
                              note=evaluation.reason)
    if not decided:
        return {"outcome": OUTCOME_FAILED, "reason": "not_pending"}
    result = apply_proposal(conn, str(record["proposal_id"]), actor=stamp, dry_run=False)
    changed = bool(result.get("changed"))
    reason = str(result.get("reason") or "")
    movie = _movie(conn, str(record.get("video_id") or ""))
    cast_after = _cast_names(movie.get("performers")) if movie else []
    details = {"write": {key: value for key, value in result.items()
                         if key in ("reason", "fields", "job_id", "cast", "performer_name")}}
    if result.get("cast") is not None:
        details["cast"] = {"before": cast_before, "after": cast_after}
    outcome = OUTCOME_APPLIED if changed else OUTCOME_CLOSED
    decision_id = _record_decision(
        conn, record, evaluation, rule_version=rule_version, outcome=outcome,
        changed=changed, actor=stamp, details=details, cast_before=cast_before,
        cast_after=cast_after, reason=f"{evaluation.reason} ({reason})")
    return {"outcome": outcome, "changed": changed, "reason": reason,
            "decision_id": decision_id, "cast_before": cast_before, "cast_after": cast_after}


def _apply_auto(conn, record: dict[str, Any], evaluation: Evaluation, *,
                actor: str, rule_version: int) -> dict[str, Any]:
    """Write what an ``auto_apply`` decision promised and count what changed."""
    outcome = _apply(conn, record, evaluation, actor=actor, rule_version=rule_version)
    cast_before, cast_after = outcome.get("cast_before"), outcome.get("cast_after")
    outcome["cast_first"] = bool(cast_before is not None and cast_after
                                 and not cast_before)
    outcome["cast_widened"] = bool(cast_before and cast_after
                                   and len(cast_after) > len(cast_before))
    _record_state(conn, record, evaluation, rule_version, defer_count=0,
                  next_attempt_at=None)
    return outcome


def _reflect(report: dict[str, Any], evaluation: Evaluation,
             outcome: dict[str, Any] | None = None) -> None:
    """Count one handled proposal into the report."""
    if evaluation.decision == DECISION_AUTO_APPLY:
        if outcome and outcome.get("outcome") == OUTCOME_APPLIED:
            report["auto_applied"] += 1
            report["changes"] += 1
        else:
            report["closed"] += 1
        if outcome and outcome.get("cast_first"):
            report["cast_first"] += 1
        elif outcome and outcome.get("cast_widened"):
            report["cast_widened"] += 1
    elif evaluation.decision == DECISION_REJECT:
        report["rejected"] += 1
    elif evaluation.decision == DECISION_DEFER:
        report["deferred"] += 1
    elif outcome and outcome.get("policy_archived"):
        report["archived"] += 1
    else:
        report["review"] += 1


def _should_archive_optional(conn, record: dict[str, Any],
                             evaluation: Evaluation) -> bool:
    """Whether an evaluated review outcome is ordinary optional history.

    The optional/required table lives in :mod:`common.automation_attention`.  One
    rule is conditional: a ``review.cast_conflict`` is optional only while the film
    still has a cast; with no cast left, the withheld names are the only record and
    the row must stay a required problem.
    """
    from common import automation_attention

    if not automation_attention.archives_optional_suggestion(
            evaluation.rule_id, evaluation.decision):
        return False
    if evaluation.rule_id == "review.cast_conflict":
        movie = _movie(conn, str(record.get("video_id") or ""))
        return bool(movie and _cast_names(movie.get("performers")))
    return True


def _archive_optional(conn, record: dict[str, Any], evaluation: Evaluation, *,
                      actor: str, rule_version: int) -> dict[str, Any]:
    from common import automation_attention
    from common.proposals import archive_policy_proposal, policy_closure_token

    token = policy_closure_token(
        conn, kind=str(record.get("kind") or ""), video_id=record.get("video_id"),
        performer_id=record.get("performer_id"), payload=record.get("payload") or {},
        evidence=record.get("evidence") or {}, confidence=record.get("confidence"),
        source=record.get("source"), source_ref=record.get("source_ref"))
    archived = archive_policy_proposal(
        conn, proposal_id=str(record["proposal_id"]), rule_id=evaluation.rule_id,
        token=token, actor="policy")
    details = {"policy_archived": True,
               "policy_version": int(automation_attention.POLICY_VERSION),
               "rule_id": evaluation.rule_id}
    stamp = f"{actor}:{evaluation.rule_id}"
    decision_id = _record_decision(
        conn, record, evaluation, rule_version=rule_version, outcome=OUTCOME_CLOSED,
        changed=False, actor=stamp, details=details,
        reason=f"{evaluation.reason} (archived as optional history)")
    _record_state(conn, record, evaluation, rule_version, defer_count=0,
                  next_attempt_at=None, details=details)
    return {"outcome": OUTCOME_CLOSED, "changed": False,
            "policy_archived": bool(archived), "decision_id": decision_id}


def _ensure_pending_for_decision(conn, record: dict[str, Any]) -> None:
    """Make a policy-closed row pending before an ordinary decision writes to it."""
    from common.proposals import reopen_policy_proposal

    if str(record.get("status") or "pending") == "pending":
        return
    if not reopen_policy_proposal(
            conn, str(record.get("proposal_id") or ""), actor="policy",
            note="rule change reopened a policy archive for evaluation"):
        raise RuntimeError("policy_row_not_reopenable")
    record["status"] = "pending"


def _handle(conn, record: dict[str, Any], evaluation: Evaluation, *,
            actor: str, rule_version: int, defer_count: int, names_now: str | None = None) -> dict[str, Any] | None:
    """Apply one evaluation, inside the caller's row savepoint."""
    if evaluation.decision == DECISION_REVIEW and _should_archive_optional(
            conn, record, evaluation):
        return _archive_optional(conn, record, evaluation, actor=actor,
                                 rule_version=rule_version)
    _ensure_pending_for_decision(conn, record)
    if evaluation.decision == DECISION_AUTO_APPLY:
        return _apply_auto(conn, record, evaluation, actor=actor,
                           rule_version=rule_version)
    if evaluation.decision == DECISION_REJECT:
        from common.proposals import decide_proposal

        decided = decide_proposal(conn, str(record["proposal_id"]), status="rejected",
                                  actor=f"{actor}:{evaluation.rule_id}",
                                  note=evaluation.reason)
        if not decided:
            raise RuntimeError("reject_lost_the_race")
        _record_decision(conn, record, evaluation, rule_version=rule_version,
                         outcome=OUTCOME_REJECTED, changed=False, actor=actor)
        _record_state(conn, record, evaluation, rule_version, defer_count=0,
                      next_attempt_at=None)
        return None
    if evaluation.decision == DECISION_DEFER:
        delay = _defer_seconds(defer_count, evaluation.rule_id)
        details: dict[str, Any] = {"retry_in_seconds": delay}
        if evaluation.rule_id == "defer.name_unknown_in_catalog":
            # Remember what the catalog knew, so the next attempt can tell whether
            # anything that could change this answer has happened since.
            details["names_version"] = names_now if names_now is not None else names_marker(conn)
            if not record.get("performer_id"):
                # The claim names somebody the catalog does not know. Waiting is only
                # worth revisiting when *that* name arrives, not when any name does.
                candidate = name_candidate(record)
                if candidate:
                    details["candidate_name"] = candidate
                    details["candidate_normalized"] = _flatten(candidate)
        _record_decision(conn, record, evaluation, rule_version=rule_version,
                         outcome=OUTCOME_DEFERRED, changed=False, actor=actor,
                         details=details)
        _record_state(conn, record, evaluation, rule_version,
                      defer_count=defer_count + 1, next_attempt_at=delay, details=details)
        return None
    _record_decision(conn, record, evaluation, rule_version=rule_version,
                     outcome=OUTCOME_QUEUED, changed=False, actor=actor)
    _record_state(conn, record, evaluation, rule_version, defer_count=0,
                  next_attempt_at=None)
    return None


def _stop_flag(conn) -> tuple[bool, str | None]:
    from common import catalog_automation_control

    return catalog_automation_control.stop_blocks(conn)


def _idle_report(*, dry_run: bool = False, stopped: bool = False,
                 stop_error: str | None = None, busy: bool = False) -> dict[str, Any]:
    return {
        "busy": busy, "dry_run": bool(dry_run), "stopped": bool(stopped),
        "stop_error": stop_error, "considered": 0, "unchanged": 0,
        "auto_applied": 0, "closed": 0, "archived": 0, "deferred": 0,
        "review": 0, "rejected": 0, "failed": 0, "changes": 0,
        "cast_first": 0, "cast_widened": 0, "samples": [], "pending": 0,
        "held_back": 0, "rules": {}, "no_writes": {}, "truncated": False,
        # ``None`` is "this pass never got to read it", which is not the same answer as an
        # empty mapping - the same rule the cause diagnostics apply to a refused section.
        "pending_by_conclusion": None,
    }


def _scene_credit_claims(conn, *, dry_run: bool, limit: int, actor: str) -> dict[str, Any]:
    """File the deterministic scene credits the queue does not hold yet.

    Part of the same pass, because a claim source that runs on its own schedule can
    queue work nobody decided to enable: this one asks the rule's own switch first and
    writes nothing in a dry run. A failure here is reported, never fatal - the queue
    keeps the claims it already has.
    """
    from common.scene_credits import queue_confirmed_credits

    try:
        return queue_confirmed_credits(
            conn, dry_run=bool(dry_run), limit=min(max(1, int(limit)), 500), actor=actor)
    except Exception as exc:  # pragma: no cover - defensive: a claim source cannot stop a pass
        return {"skipped": f"pass_failed:{type(exc).__name__}"}


#: Every stage of one pass except the decision loop, and the rule that answers for it.
#: ``None`` means no rule switch owns the stage: the legacy policy triage defers
#: foreign rows on every batch, so a scoped pass must never run it as a side effect.
STAGE_OWNERS: dict[str, str | None] = {
    "scene_credit_claims": "auto_apply.confirmed_scene_credit",
    "cast_corrections": "auto_apply.canonical_credit_spelling",
    "legacy_policy": None,
}


def stage_scope(rule_ids: Iterable[str] | None) -> dict[str, Any]:
    """Which stages a rule scope runs, and which it leaves out.

    No scope is the whole pass - what the scheduled run has always done, and what it
    will keep doing. A scope keeps the decision loop (narrowed to the requested
    rules) and only the stages those rules own. An id the engine does not implement
    is reported as unknown instead of silently widening or emptying the pass.
    """
    requested = sorted({str(rule_id) for rule_id in (rule_ids or ()) if str(rule_id or "").strip()})
    if not requested:
        return {"requested": None, "unknown": [], "stages": ["decisions", *STAGE_OWNERS]}
    known = {entry.rule_id for entry in RULES}
    stages = ["decisions"] + [stage for stage, owner in STAGE_OWNERS.items()
                              if owner is not None and owner in requested]
    return {"requested": requested,
            "unknown": [rule_id for rule_id in requested if rule_id not in known],
            "stages": stages}


def _scope_marker(stage: str, *, dry_run: bool) -> dict[str, Any]:
    """What a stage that was not run reports, so the absence is evidence and not a gap."""
    return {"skipped": "outside_rule_scope", "rule_id": STAGE_OWNERS[stage],
            "dry_run": bool(dry_run), "changed": 0}


#: Where a scoped pass left the decision queue between passes, keyed by the rule scope
#: that put it there. The queue is ordered ``(created_at, proposal_id)`` and a row the
#: pass must not decide is deliberately left with no state row, so it is unsettled for
#: the next pass as well: without a position of its own, a scoped pass re-read the same
#: page forever and a claim filed behind a backlog longer than one batch was unreachable
#: at any limit. A scope cannot be widened by a bad cursor, only by a bad scope row, so
#: an unreadable position here means the head of the queue rather than a refusal.
DECISION_CURSOR_KEY = "catalog_automation_decision_after"
#: Distinct scopes remembered; the rule registry is small and bounded, and the oldest
#: entry is dropped so the row cannot grow without limit.
DECISION_CURSOR_SCOPES = 16


def scope_signature(rule_ids: Iterable[str] | None) -> str:
    """The scope a queue position belongs to, so two scopes cannot move each other."""
    return ",".join(sorted({str(rule_id).strip() for rule_id in (rule_ids or ())
                            if str(rule_id or "").strip()}))


def _cursor_us(value: Any) -> int | None:
    """A stored position time in microseconds; ``extract`` answers with an exact number."""
    if isinstance(value, bool):
        return None
    try:
        rounded = round(float(value))
    except (OverflowError, TypeError, ValueError):
        return None
    return int(rounded) if rounded > 0 else None


def _queue_time_us(conn, proposal_id: str) -> int | None:
    """Where a queue row really sits in ``(created_at, proposal_id)``, to the microsecond.

    The epoch this module reads for ``created_at`` is whole seconds, while the column
    carries microseconds, so a position taken from a record would compare as *earlier*
    than the row it came from and the page behind it would be read again. The row is
    locked by the pass that read it, so this is the same value the ordering used.
    """
    try:
        row = conn.execute(
            "SELECT extract(epoch FROM created_at) * 1000000 FROM video_proposals"
            " WHERE proposal_id = %s", (str(proposal_id),)).fetchone()
    except Exception:
        return None
    return _cursor_us(row[0]) if row else None


def _decode_decision_cursors(value: Any) -> dict[str, Any]:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if not isinstance(value, str):
        return {}
    try:
        body = json.loads(value)
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    cursors: dict[str, Any] = {}
    for signature, entry in body.items():
        if not isinstance(signature, str) or not isinstance(entry, dict):
            continue
        at_us = _cursor_us(entry.get("at_us"))
        proposal_id = entry.get("proposal_id")
        if at_us is None or not isinstance(proposal_id, str) or not proposal_id:
            continue
        cursors[signature] = {"at_us": at_us, "proposal_id": proposal_id}
    return cursors


def stored_decision_cursors(conn) -> dict[str, Any]:
    """Every stored queue position; absent or unreadable is an empty map."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = %s",
                           (DECISION_CURSOR_KEY,)).fetchone()
    except Exception:
        return {}
    return _decode_decision_cursors(row[0] if row is not None else None)


def decision_cursor(conn, signature: str) -> tuple[int | None, str]:
    """``(at_us, proposal_id)`` a scoped pass resumes after; ``None`` is the head."""
    if not signature:
        return (None, "")
    entry = stored_decision_cursors(conn).get(signature) or {}
    return (entry.get("at_us"), str(entry.get("proposal_id") or ""))


def _write_decision_cursors(conn, cursors: dict[str, Any]) -> None:
    keep = list(cursors.items())[-DECISION_CURSOR_SCOPES:]
    conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s)"
                 " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (DECISION_CURSOR_KEY, json.dumps(dict(keep), ensure_ascii=False)))


def _store_decision_cursor(conn, signature: str, proposal_id: str) -> None:
    position = _queue_time_us(conn, proposal_id)
    if position is None or not str(proposal_id or ""):
        # A position that cannot be compared is no position: the next pass reads the head
        # of the queue again, which is the release behavior rather than a skipped row.
        return
    cursors = stored_decision_cursors(conn)
    cursors.pop(signature, None)
    cursors[signature] = {"at_us": position, "proposal_id": str(proposal_id)}
    _write_decision_cursors(conn, cursors)


def _forget_decision_cursor(conn, signature: str) -> None:
    cursors = stored_decision_cursors(conn)
    if signature not in cursors:
        return
    cursors.pop(signature, None)
    _write_decision_cursors(conn, cursors)


def _page_holds_no_work(report: dict[str, Any], records: list[dict[str, Any]],
                        batch: int) -> bool:
    """A full page whose every row belonged to another rule, so nothing here settled.

    ``considered`` can be shorter than the page when the emergency switch ended the pass
    part-way; that page is not stepped over, because its unseen rows stay ahead.
    """
    if len(records) < batch:
        return False
    if report["considered"] != len(records):
        return False
    return report["out_of_scope"] == report["considered"]


def _record_queue_position(conn, report: dict[str, Any], *, signature: str,
                           records: list[dict[str, Any]], batch: int, dry_run: bool,
                           before_cursor: tuple[int | None, str],
                           cursor_rewound: bool) -> None:
    """Leave the queue where the next scoped pass should pick it up, and say so.

    A page that was full and held nothing this scope may decide is stepped over, so the
    next pass starts behind it instead of reading the same page forever. A page that held
    work for this scope needs no position: the rows it settled drop out of the selection
    by themselves, and a short page means the tail was reached.
    """
    if not dry_run:
        if _page_holds_no_work(report, records, batch):
            _store_decision_cursor(conn, signature, records[-1]["proposal_id"])
        elif records or cursor_rewound:
            _forget_decision_cursor(conn, signature)
    after_cursor = before_cursor if dry_run else decision_cursor(conn, signature)
    report["decision_cursor"] = {
        "scope": signature,
        "before": before_cursor[0], "before_proposal_id": before_cursor[1],
        "after": after_cursor[0], "after_proposal_id": after_cursor[1],
        "rewound": cursor_rewound,
    }


def run_with_advisory_lock(
    conn,
    *,
    dry_run: bool = False,
    limit: int = DEFAULT_BATCH,
    actor: str = "automation",
    rule_ids: Iterable[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Run ``run()`` under a non-blocking PostgreSQL transaction advisory lock.

    ``rule_ids`` is a real scope, not a hint: only the decision loop for those rules
    and the stages they own run, and everything else reports itself skipped.
    """
    stopped, stop_error = _stop_flag(conn)
    if stopped:
        return _idle_report(dry_run=dry_run, stopped=True, stop_error=stop_error)
    if not dry_run and hasattr(conn, "execute"):
        row = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (AUTOMATION_RUN_LOCK_ID,)).fetchone()
        if row is not None and not bool(row[0]):
            return _idle_report(dry_run=False, busy=True)
    scope = stage_scope(rule_ids)
    if scope["unknown"]:
        # A typo must not turn into a full pass, nor into an empty one that looks
        # like a clean run: refuse, write nothing, name the ids.
        report = _idle_report(dry_run=dry_run)
        report["busy"] = False
        report["scope_refused"] = True
        report["unknown_rule_ids"] = scope["unknown"]
        report["scope"] = {**scope, "stages": []}
        return report
    ran = set(scope["stages"])
    # Queue the deterministic claims first, so one pass files and decides them. The
    # claim source reads the rule's switch, which needs the registry row to exist.
    ensure_rules(conn, scope["requested"])
    claims = (_scene_credit_claims(conn, dry_run=dry_run, limit=limit, actor=actor)
              if "scene_credit_claims" in ran else _scope_marker("scene_credit_claims", dry_run=dry_run))
    report = run(conn, dry_run=dry_run, limit=limit, actor=actor,
                 rule_ids=scope["requested"], now=now)
    report["busy"] = False
    if not report.get("stopped"):
        stopped, stop_error = _stop_flag(conn)
        if stopped:
            report["stopped"] = True
            report["stop_error"] = stop_error
    if not report.get("stopped"):
        report["scene_credit_claims"] = claims
        if "cast_corrections" in ran:
            from common.cast_corrections import DEFAULT_LIMIT, correct_confirmed_cast_spellings

            report["cast_corrections"] = correct_confirmed_cast_spellings(
                conn, dry_run=bool(dry_run), limit=min(max(1, int(limit)), DEFAULT_LIMIT),
                actor=actor)
        else:
            report["cast_corrections"] = _scope_marker("cast_corrections", dry_run=dry_run)
        if "legacy_policy" in ran:
            from common.legacy_proposal_policy import run_legacy_policy

            report["legacy_policy"] = run_legacy_policy(
                conn, dry_run=bool(dry_run), limit=min(max(1, int(limit)), DEFAULT_LIMIT),
                actor=actor)
        else:
            report["legacy_policy"] = _scope_marker("legacy_policy", dry_run=dry_run)
    report["scope"] = {"requested": scope["requested"], "ran": sorted(ran),
                       "skipped_stages": [stage for stage in STAGE_OWNERS
                                          if stage not in ran]}
    return report


def scheduled_pass(
    conn,
    *,
    dry_run: bool = False,
    limit: int = DEFAULT_BATCH,
    actor: str = "automation",
    explicit_rule_ids: Iterable[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """What the sync daemon and the library-sync stage run, with the stored scope applied.

    :func:`run_with_advisory_lock` is the engine and takes the scope as given; this is
    the scheduled shape of it. The scope an operator stored in ``meta`` is read on every
    pass, so a restart cannot quietly return the slot to the general policy, and a stored
    scope that cannot be honoured stops the pass instead of falling back to it.
    """
    from common import catalog_automation_control

    scope = catalog_automation_control.resolve_scheduler_scope(
        conn, explicit_rule_ids=explicit_rule_ids)
    if scope.get("error"):
        report = _idle_report(dry_run=dry_run)
        report["busy"] = False
        report["scope_refused"] = True
        report["scope_error"] = scope["error"]
        report["scope_source"] = scope.get("source")
        report["scope"] = {"requested": None, "unknown": [], "stages": [], "ran": [],
                           "skipped_stages": []}
        return report
    return run_with_advisory_lock(conn, dry_run=dry_run, limit=limit, actor=actor,
                                  rule_ids=scope.get("rule_ids"), now=now)


def _stop_mid_run(conn, report: dict[str, Any]) -> bool:
    if report.get("dry_run"):
        return False
    stopped, stop_error = _stop_flag(conn)
    if not stopped:
        return False
    report["stopped"] = True
    report["stop_error"] = stop_error
    return True


#: The claims whose writer appends a name to ``videos.performers`` and journals the
#: list it changed, so their ``cast_before`` has to be the cast the write meets.
_CAST_WRITE_KINDS = frozenset({"cast", "duplicate_cast"})


def _reheld_cast_write(conn, record: dict[str, Any], evaluation: Evaluation, *,
                       rules: dict[str, Any], current: float, answers_fn) -> Evaluation:
    """Decide a cast write again on the film the write will actually change.

    The batch read this record came from is a copy of an older moment: a sync can
    relink the film to another scene, or a person can set a cast list of their own,
    after the claim was evaluated and before the writer holds the row. Taking the
    film's lock here and drawing the conclusion again means the write stands on the
    state it changes, and that ``cast_before`` is that state rather than the batch's
    stale copy - which is what lets one append be taken back without erasing the
    others of the same film.

    Nothing is decided differently: :func:`evaluate` runs again, so the same identity,
    consent and operator-switch conditions answer, and abstain the moment they stop
    holding. The film row is locked before the override row, the order the cast
    writers already use, and that same film lock is what a concurrent override insert
    waits on through its foreign key.
    """
    if (evaluation.decision != DECISION_AUTO_APPLY
            or str(record.get("kind") or "") not in _CAST_WRITE_KINDS):
        return evaluation
    video_id = str(record.get("video_id") or "")
    if not video_id:
        return evaluation
    row = conn.execute("SELECT performers FROM videos WHERE id = %s FOR UPDATE",
                       (video_id,)).fetchone()
    conn.execute("SELECT 1 FROM video_metadata_overrides WHERE video_id = %s FOR UPDATE",
                 (video_id,))
    if row is not None:
        record["_cast_before"] = row[0]
    return evaluate(conn, record, rules=rules, now=current, answers_fn=answers_fn)


def _process_claim_record(conn, record: dict[str, Any], report: dict[str, Any], *,
                          dry_run: bool, rules: dict[str, Any], current: float,
                          wanted: set[str] | None, batch_lookup, actor: str,
                          names_now: str) -> None:
    report["considered"] += 1
    evaluation = None
    # Until the row is known to answer to a requested rule, nothing about it may be
    # touched - not the film lock a re-decision takes, not a failure deferral.
    in_scope = not wanted
    try:
        evaluation = evaluate(conn, record, rules=rules, now=current,
                              answers_fn=batch_lookup)
        if wanted and evaluation.rule_id not in wanted:
            report["out_of_scope"] += 1
            _note_no_write(report, "out_of_scope", evaluation.rule_id)
            return
        in_scope = True
        if not dry_run:
            evaluation = _reheld_cast_write(conn, record, evaluation, rules=rules,
                                            current=current, answers_fn=batch_lookup)
            # Re-deciding on the locked film can move the conclusion to a blocking
            # rule; a scoped pass stops there and writes nothing.
            if wanted and evaluation.rule_id not in wanted:
                in_scope = False
                report["out_of_scope"] += 1
                _note_no_write(report, "out_of_scope", evaluation.rule_id)
                return
        version = int((rules.get(evaluation.rule_id) or {}).get("rule_version") or 1)
        settled = _settled_conclusion(conn, record, version, current,
                                      rule_id=evaluation.rule_id)
        if settled is not None:
            if not dry_run:
                _refresh_state_inputs(conn, record)
            report["unchanged"] += 1
            _note_no_write(report, "settled", evaluation.rule_id, settled)
            return
        defer_count = _defer_count(conn, str(record["proposal_id"]))
        if dry_run:
            _count_dry_run(report, conn, record, evaluation)
            _tally_rule_decision(report, evaluation)
            return
        outcome = _with_row_savepoint(
            conn, _handle, conn, record, evaluation, actor=actor,
            rule_version=version, defer_count=defer_count, names_now=names_now)
        _reflect(report, evaluation, outcome)
    except Exception as exc:
        if not in_scope:
            # A row the pass does not own stays exactly as it was: counted so the
            # operator sees it, journaled nowhere, not deferred to a later attempt.
            report["scope_untouched_errors"] += 1
            _add_sample(report, {"proposal_id": record.get("proposal_id"),
                                 "scope": "untouched", "error": type(exc).__name__})
            return
        report["failed"] += 1
        _record_failure(conn, record, evaluation, exc, actor=actor, now=current)
        _add_sample(report, {"proposal_id": record.get("proposal_id"),
                             "rule_id": getattr(evaluation, "rule_id", None),
                             "error": type(exc).__name__, "detail": str(exc)[:200]})
        return
    _tally_rule_decision(report, evaluation)
    _add_sample(report, {"proposal_id": record.get("proposal_id"),
                         "kind": record.get("kind"), "rule_id": evaluation.rule_id,
                         "decision": evaluation.decision, "details": evaluation.details})


def _queue_rows(conn, *, columns_sql: str, settled: str, dry_run: bool, batch: int,
                after: tuple[int | None, str] | None, current: float,
                woken_defer_ids: list[str], names_now: str):
    """One page of the unsettled queue, optionally resuming after a stored position.

    The position is a keyset on the same ``(created_at, proposal_id)`` the ordering uses,
    so resuming cannot skip or repeat a row that is still unsettled when the page is read.
    """
    from common.proposals import POLICY_ACTOR_PREFIX

    arguments: list[Any] = [POLICY_ACTOR_PREFIX + "%", current, woken_defer_ids, names_now]
    keyset = ""
    if after and after[0] is not None and after[1]:
        # ``at_us`` is a microsecond count, because the epoch this module reads for
        # ``created_at`` is truncated to whole seconds and would compare as earlier than
        # the row the position came from, leaving that whole second inside the next page.
        keyset = " AND (p.created_at, p.proposal_id) > (to_timestamp(%s / 1000000.0), %s)"
        arguments.extend([after[0], after[1]])
    arguments.append(batch)
    return conn.execute(
        columns_sql + settled + keyset
        + " ORDER BY p.created_at, p.proposal_id LIMIT %s"
        + ("" if dry_run else " FOR UPDATE OF p SKIP LOCKED"),
        tuple(arguments),
    ).fetchall()


#: The pending queue grouped by the conclusion already stored for each claim. The queue
#: predicate skips a row whose stored fingerprint still holds, so without this grouping the
#: rows a pass never saw are indistinguishable from rows that do not exist.
_PENDING_CONCLUSIONS_SQL = (
    "SELECT coalesce(s.decision, 'unsettled'), count(*)"
    " FROM video_proposals p"
    " LEFT JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
    " WHERE p.status = 'pending' GROUP BY 1"
)


def _pending_by_conclusion(conn) -> dict[str, int]:
    return {str(row[0]): int(row[1])
            for row in conn.execute(_PENDING_CONCLUSIONS_SQL).fetchall()}


def run(conn, *, dry_run: bool = False, limit: int = DEFAULT_BATCH,
        actor: str = "automation", rule_ids: Iterable[str] | None = None,
        now: float | None = None) -> dict[str, Any]:
    """Evaluate the waiting queue and act on what the rules allow.

    Runs in the caller's transaction: either the whole batch is committed by the
    caller, or nothing is. Proposals are locked with ``SKIP LOCKED`` so two
    workers split the queue instead of both deciding the same row. A failing
    proposal is rolled back to its own savepoint and reported, so one bad row
    cannot stop the rest.

    ``rule_ids`` narrows the pass to the rules named: a row another rule answers
    for is counted in ``out_of_scope`` and left exactly as it was, with no state
    row, no deferral and no failure journal. Because such a row is left unsettled it
    would otherwise fill the window on every pass, so a narrowed pass also carries a
    queue position (:data:`DECISION_CURSOR_KEY`) and steps over the rows it may not
    decide instead of re-reading them.
    """
    current = float(now) if now is not None else time.time()
    batch = max(1, min(int(limit), MAX_BATCH))
    wanted = {str(rule_id) for rule_id in rule_ids} if rule_ids else None
    stopped, stop_error = _stop_flag(conn)
    if stopped:
        return _idle_report(dry_run=dry_run, stopped=True, stop_error=stop_error)
    ensure_rules(conn, sorted(wanted) if wanted else None)
    rules = load_rules(conn)
    # A proposal whose conclusion still holds is not selected at all. Without this
    # the pass always read the oldest ``batch`` pending rows, so a queue holding more
    # than one batch of review rows never reached the rows behind them: the same 200
    # were re-read on every pass while the rest of the queue waited forever.
    names_now = names_marker(conn)
    woken_defer_ids = _woken_defer_proposal_ids(conn, current)
    settled = (
        " AND (s.proposal_id IS NULL"
        f" OR s.payload_hash IS DISTINCT FROM {payload_fingerprint('p')}"
        f" OR s.rules_epoch IS DISTINCT FROM {RULES_EPOCH_SQL}"
        " OR (s.decision = 'defer' AND (s.next_attempt_at IS NULL"
        "     OR s.next_attempt_at <= to_timestamp(%s))"
        # Waiting for a name is only worth another look when a name arrived - and with
        # a recorded candidate, only when *that* name arrived. A deferral written
        # before candidates were recorded falls back to the marker, so it is
        # re-decided once and then follows the precise question.
        "     AND NOT (s.rule_id = 'defer.name_unknown_in_catalog'"
        "              AND CASE WHEN coalesce(s.details->>'candidate_name', '') <> ''"
        "                       THEN NOT (s.proposal_id = ANY(%s))"
        "                       ELSE s.details->>'names_version' = %s END)))"
    )
    # Pending claims are the queue. A policy-archived suggestion is selected only
    # when its stored fingerprint or rules epoch no longer describes today's world,
    # so a rule change gets one fresh evaluation instead of being forgotten.
    policy_status = (
        " WHERE (p.status = 'pending' OR (p.status = 'skipped'"
        "   AND p.decided_by LIKE %s"
        "   AND s.proposal_id IS NOT NULL"
        f"   AND (s.payload_hash IS DISTINCT FROM {payload_fingerprint('p')}"
        f"        OR s.rules_epoch IS DISTINCT FROM {RULES_EPOCH_SQL})))"
    )
    # A scoped pass resumes where the last one stopped; an unscoped pass judges every
    # row it reads, so it has no reason to hold a position and reads from the head.
    signature = scope_signature(wanted)
    before_cursor = decision_cursor(conn, signature)
    queue_sql = ("SELECT " + ", ".join("p." + column for column in PROPOSAL_COLUMNS)
                 + ", v.performers FROM video_proposals p"
                 " LEFT JOIN videos v ON v.id = p.video_id"
                 " LEFT JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
                 + policy_status)
    queue = {"columns_sql": queue_sql, "settled": settled, "dry_run": dry_run,
             "batch": batch, "current": current, "woken_defer_ids": woken_defer_ids,
             "names_now": names_now}
    rows = _queue_rows(conn, after=before_cursor, **queue)
    cursor_rewound = False
    if not rows and signature and any(before_cursor):
        # Nothing is left ahead of the position, so the ring wraps and the oldest
        # unsettled claim is read on this pass rather than the next one.
        rows = _queue_rows(conn, after=None, **queue)
        cursor_rewound = True
    pending_total = int(conn.execute(
        "SELECT count(*) FROM video_proposals WHERE status = 'pending'").fetchone()[0])

    records = []
    for raw in rows:
        record = _as_record(raw[:-1])
        record["_cast_before"] = raw[-1]
        records.append(record)

    name_records = [r for r in records if str(r.get("kind") or "") in NAME_KINDS]
    batch_answers = _batch_name_answers(conn, name_records) if name_records else {}

    def _batch_lookup(_conn, rec):
        key = ("id", str(rec["performer_id"])) if rec.get("performer_id") else ("cand", name_candidate(rec))
        if key in batch_answers:
            return batch_answers[key]
        return _name_answers(_conn, rec)

    report: dict[str, Any] = {"dry_run": bool(dry_run), "considered": 0, "unchanged": 0,
                              "out_of_scope": 0, "scope_untouched_errors": 0,
                              "auto_applied": 0, "closed": 0, "archived": 0,
                              "deferred": 0, "review": 0, "rejected": 0, "failed": 0,
                              "changes": 0, "cast_first": 0, "cast_widened": 0,
                              "samples": [], "pending": pending_total,
                              "held_back": max(0, pending_total - len(rows)),
                              "rules": {}, "no_writes": {}, "truncated": len(rows) >= batch,
                              "stopped": False, "stop_error": None,
                              "pending_by_conclusion": None}
    if dry_run:
        # A preview is read by someone asking "why is nothing happening", so it has to answer
        # for the rows it did not look at as well as the ones it did: ``considered: 0`` with a
        # nonzero ``pending`` is a settled queue or a short batch window, and only this
        # grouping says which. Counts per stored conclusion - no film, no proposal, no name.
        report["pending_by_conclusion"] = _pending_by_conclusion(conn)
    for record in records:
        if _stop_mid_run(conn, report):
            break
        _process_claim_record(
            conn, record, report, dry_run=dry_run, rules=rules, current=current,
            wanted=wanted, batch_lookup=_batch_lookup, actor=actor, names_now=names_now)
    if signature:
        _record_queue_position(conn, report, signature=signature, records=records,
                               batch=batch, dry_run=dry_run,
                               before_cursor=before_cursor,
                               cursor_rewound=cursor_rewound)
    return report


def _record_failure(conn, record: dict[str, Any], evaluation: Any, exc: Exception, *,
                    actor: str, now: float) -> None:
    """A pass that raised is history, not silence.

    The claim's own writes are rolled back, so the film is untouched. What has to
    survive is the fact that this happened: without a failed row the panel cannot
    show it, and the claim is selected again on the very next pass - a poison claim
    failing quietly, forever. The claim is therefore put back with the usual backoff
    and the failure is written where the panel already looks for it.
    """
    proposal_id = str(record.get("proposal_id") or "")
    if not proposal_id:
        return
    if str(record.get("status") or "pending") != "pending":
        # A failed re-evaluation of a policy archive must not hide the failure
        # behind a skipped row; put the claim back so attention can show it.
        from common.proposals import reopen_policy_proposal

        try:
            if reopen_policy_proposal(conn, proposal_id, actor="policy",
                                      note="evaluation failed; reopened for retry"):
                record["status"] = "pending"
        except Exception:
            pass
    rule_id = getattr(evaluation, "rule_id", None)
    if not rule_id:
        row = conn.execute("SELECT rule_id FROM automation_proposal_state"
                           " WHERE proposal_id = %s", (proposal_id,)).fetchone()
        rule_id = str(row[0]) if row and row[0] else "automation.unclassified_failure"
    delay = _defer_seconds(_defer_count(conn, proposal_id) + 1)
    details = {"error": type(exc).__name__, "detail": str(exc)[:300],
               "retry_in_seconds": delay}
    decision = getattr(evaluation, "decision", None) or DECISION_DEFER
    conn.execute("SAVEPOINT automation_failure")
    try:
        conn.execute(
            "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id,"
            " rule_version, decision, outcome, reason, changed, details, actor)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, %s::jsonb, %s)",
            (proposal_id, record.get("video_id"), str(record.get("kind") or ""),
             str(rule_id), int(getattr(evaluation, "rule_version", 1) or 1), str(decision),
             OUTCOME_FAILED, "The write raised and was rolled back: " + type(exc).__name__,
             json.dumps(details, default=str), str(actor)))
        # The inputs are recorded as the database has them, so the retry really is
        # gated by the backoff and not by a fingerprint that looks out of date.
        conn.execute(
            "INSERT INTO automation_proposal_state (proposal_id, rule_id, decision,"
            " evaluated_hash, payload_hash, rules_epoch, evaluated_at, defer_count,"
            " next_attempt_at, details)"
            f" SELECT %s, %s, 'defer', %s, {payload_fingerprint('p')}, {RULES_EPOCH_SQL},"
            " CURRENT_TIMESTAMP, 1, CURRENT_TIMESTAMP + make_interval(secs => %s), %s::jsonb"
            " FROM video_proposals p WHERE p.proposal_id = %s"
            " ON CONFLICT (proposal_id) DO UPDATE SET decision = 'defer',"
            " payload_hash = EXCLUDED.payload_hash, rules_epoch = EXCLUDED.rules_epoch,"
            " defer_count = automation_proposal_state.defer_count + 1,"
            " next_attempt_at = EXCLUDED.next_attempt_at,"
            " details = automation_proposal_state.details || EXCLUDED.details,"
            " evaluated_at = CURRENT_TIMESTAMP",
            (proposal_id, str(rule_id), "failed", delay,
             json.dumps(details, default=str), proposal_id))
        conn.execute("RELEASE SAVEPOINT automation_failure")
    except Exception:
        # Recording the failure must not become a second failure.
        conn.execute("ROLLBACK TO SAVEPOINT automation_failure")
        conn.execute("RELEASE SAVEPOINT automation_failure")


def _add_sample(report: dict[str, Any], entry: dict[str, Any]) -> None:
    if len(report["samples"]) < 20:
        report["samples"].append(entry)


def _defer_count(conn, proposal_id: str) -> int:
    row = conn.execute(
        "SELECT defer_count FROM automation_proposal_state WHERE proposal_id = %s",
        (proposal_id,)).fetchone()
    return int(row[0] or 0) if row else 0


def _with_row_savepoint(conn, operation, *args, **kwargs):
    """Run one proposal's writes so a failure cannot abort the whole batch."""
    conn.execute("SAVEPOINT automation_row")
    try:
        result = operation(*args, **kwargs)
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT automation_row")
        conn.execute("RELEASE SAVEPOINT automation_row")
        raise
    conn.execute("RELEASE SAVEPOINT automation_row")
    return result


def _count_dry_run(report: dict[str, Any], conn, record: dict[str, Any],
                   evaluation: Evaluation) -> None:
    """Preview one claim: the counter it lands in, and why it is not a write.

    A preview that answers ``auto_applied: 0`` has not answered the operator's next question,
    because three different queues read the same way - claims waiting on a name, claims held
    for a person, claims the rules refuse outright. ``no_writes`` keeps them apart by rule and
    decision: codes, never a film, a proposal or a name.
    """
    if evaluation.decision == DECISION_AUTO_APPLY:
        report["auto_applied"] += 1
        return
    if evaluation.decision == DECISION_REJECT:
        bucket, decision = "rejected", DECISION_REJECT
    elif evaluation.decision == DECISION_DEFER:
        bucket, decision = "deferred", DECISION_DEFER
    elif _should_archive_optional(conn, record, evaluation):
        bucket, decision = "archived", "archive"
    else:
        bucket, decision = "review", DECISION_REVIEW
    report[bucket] += 1
    _note_no_write(report, "not_a_write", evaluation.rule_id, decision)


def _tally_rule_decision(report: dict[str, Any], evaluation: Evaluation) -> None:
    bucket = report["rules"].setdefault(evaluation.rule_id, {})
    bucket[evaluation.decision] = bucket.get(evaluation.decision, 0) + 1


def _note_no_write(report: dict[str, Any], code: str, rule_id: str | None = None,
                   decision: str | None = None) -> None:
    """One more claim this pass wrote nothing about, filed under why."""
    key = "|".join(str(part) for part in (code, rule_id, decision) if part)
    stops = report.setdefault("no_writes", {})
    stops[key] = stops.get(key, 0) + 1


# --------------------------------------------------------------------------- #
# Undo
# --------------------------------------------------------------------------- #


def revert_decision(conn, decision_id: int, *, dry_run: bool = True,
                    actor: str = "automation", force: bool = False) -> dict[str, Any]:
    """Take back what one automatic decision wrote, unless somebody edited since.

    The write is restored only when the film still holds exactly what the
    automation left there. A later manual edit is a conflict: restoring the old
    value would destroy it, so the report says what changed and nothing is
    touched (``force`` is the deliberate exception).
    """
    row = conn.execute(
        "SELECT decision_id, proposal_id, video_id, rule_id, outcome, changed, details,"
        "       reverted_at FROM automation_decisions WHERE decision_id = %s"
        + ("" if dry_run else " FOR UPDATE"),
        (int(decision_id),),
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": "unknown_decision"}
    if row[7] is not None:
        return {"ok": False, "reason": "already_reverted", "decision_id": int(decision_id)}
    if str(row[4]) not in (OUTCOME_APPLIED, OUTCOME_CLOSED):
        return {"ok": False, "reason": "not_revertible", "outcome": str(row[4]),
                "decision_id": int(decision_id)}
    if not bool(row[5]):
        return {"ok": False, "reason": "nothing_was_written", "decision_id": int(decision_id)}

    details = _json(row[6])
    video_id = str(row[2] or "")
    cast = details.get("cast") or {}
    before = [str(name) for name in (cast.get("before") or details.get("before") or [])]
    after = [str(name) for name in (cast.get("after") or details.get("after") or [])]
    if not before and not after:
        # A metadata write goes through the revision-checked override and its own
        # audit trail, so it is reverted there, with the revision check that
        # produced it - not by writing a field back from here.
        return {"ok": False, "reason": "revert_through_metadata_history",
                "detail": "The change is an override with its own revision; revert it in"
                          " the metadata history.",
                "decision_id": int(decision_id)}

    # The film is read under its own lock, the way the cast writer takes it, so what
    # is compared below is what the restore finds: a write that landed after this
    # pass reported itself as a conflict instead of being overwritten. A preview stays
    # a reader.
    movie = conn.execute("SELECT performers FROM videos WHERE id = %s"
                         + ("" if dry_run else " FOR UPDATE"),
                         (video_id,)).fetchone()
    if movie is None:
        return {"ok": False, "reason": "unknown_video", "decision_id": int(decision_id)}
    current = _cast_names(movie[0])
    conflict = current != after
    report: dict[str, Any] = {"ok": True, "decision_id": int(decision_id), "dry_run": bool(dry_run),
                              "video_id": video_id, "rule_id": str(row[3]),
                              "cast_before": before, "cast_after": after,
                              "cast_now": current, "conflict": conflict, "changed": False}
    if conflict and not force:
        report.update({"ok": False, "reason": "changed_since_automation",
                       "detail": "the cast no longer holds what the automation wrote"})
        return report
    if dry_run:
        report["would_restore"] = before
        return report

    if current != before:
        conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                     (json.dumps(before, ensure_ascii=False), video_id))
        report["changed"] = True
    conn.execute(
        "UPDATE automation_decisions SET reverted_at = CURRENT_TIMESTAMP, reverted_by = %s"
        " WHERE decision_id = %s", (str(actor)[:120], int(decision_id)))
    conn.execute(
        "INSERT INTO video_proposal_events (proposal_id, action, from_status, to_status,"
        " actor, note) SELECT proposal_id, 'reverted', status, 'skipped', %s, %s"
        " FROM video_proposals WHERE proposal_id = %s",
        (str(actor)[:120], f"automation revert of decision {int(decision_id)}", str(row[1])))
    conn.execute(
        "UPDATE video_proposals SET status = 'skipped', decided_at = CURRENT_TIMESTAMP,"
        " decided_by = %s, applied_at = NULL, applied_by = NULL,"
        " updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
        (str(actor)[:120], str(row[1])))
    _record_revert_decision(conn, row, actor=actor)
    return report


def _record_revert_decision(conn, row, *, actor: str) -> None:
    conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id, rule_version,"
        " decision, outcome, reason, changed, details, actor)"
        " SELECT proposal_id, video_id, kind, rule_id, rule_version, 'review', 'reverted',"
        "        %s, true, jsonb_build_object('reverts', %s), %s"
        " FROM automation_decisions WHERE decision_id = %s",
        (f"reverted by {actor}", int(row[0]), str(actor)[:120], int(row[0])),
    )


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def automation_stats(conn, *, hours: int = 168) -> dict[str, Any]:
    """What the automation did, and what it refused to do, in one window."""
    window = max(1, min(int(hours), 8760))
    totals = conn.execute(
        "SELECT count(*) FILTER (WHERE outcome = 'applied'),"
        "       count(*) FILTER (WHERE outcome = 'closed' AND decision = 'auto_apply'),"
        "       count(*) FILTER (WHERE outcome = 'deferred'),"
        "       count(*) FILTER (WHERE outcome = 'queued_for_review'),"
        "       count(*) FILTER (WHERE outcome = 'rejected'),"
        "       count(*) FILTER (WHERE outcome = 'failed'),"
        "       count(*) FILTER (WHERE outcome = 'reverted'),"
        "       count(*) FILTER (WHERE changed),"
        "       count(*) FILTER (WHERE cast_first),"
        "       count(*) FILTER (WHERE cast_widened),"
        "       count(DISTINCT video_id) FILTER (WHERE changed),"
        "       count(*) FILTER (WHERE decision = 'review'"
        "                        AND details->>'conflict' = 'true')"
        " FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)",
        (window,),
    ).fetchone()
    by_rule = conn.execute(
        "SELECT rule_id, decision, count(*), count(*) FILTER (WHERE changed)"
        " FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        " GROUP BY rule_id, decision ORDER BY count(*) DESC, rule_id",
        (window,),
    ).fetchall()
    waiting = conn.execute(
        "SELECT decision, count(*), count(*) FILTER (WHERE next_attempt_at IS NOT NULL"
        "       AND next_attempt_at > CURRENT_TIMESTAMP)"
        " FROM automation_proposal_state GROUP BY decision ORDER BY decision").fetchall()
    archived_row = conn.execute(
        "SELECT count(*) FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        "   AND outcome = 'closed' AND decision = 'review'"
        "   AND details->>'policy_archived' = 'true'",
        (window,),
    ).fetchone()
    policy_archived = int(archived_row[0] or 0) if archived_row else 0
    return {
        "since_hours": window,
        "applied": int(totals[0]), "closed_without_change": int(totals[1]),
        "policy_archived": policy_archived,
        "deferred": int(totals[2]), "queued_for_review": int(totals[3]),
        "rejected": int(totals[4]), "failed": int(totals[5]), "reverted": int(totals[6]),
        "changes": int(totals[7]), "cast_first": int(totals[8]),
        "cast_widened": int(totals[9]), "videos_changed": int(totals[10]),
        "conflicts": int(totals[11]),
        "by_rule": [{"rule_id": str(row[0]), "decision": str(row[1]),
                     "decisions": int(row[2]), "changes": int(row[3])} for row in by_rule],
        "state": [{"decision": str(row[0]), "proposals": int(row[1]),
                   "waiting": int(row[2])} for row in waiting],
    }


def rule_catalog() -> list[dict[str, Any]]:
    """The rules as this module defines them, for the panel's rule list."""
    return [{"rule_id": entry.rule_id, "decision": entry.decision, "title": entry.title,
             "reason": entry.reason, "rule_version": entry.version,
             "default_enabled": entry.default_enabled,
             "audit_dependent": entry.audit_dependent} for entry in RULES]


DECISION_COLUMNS = ("decision_id", "proposal_id", "video_id", "kind", "rule_id",
                    "rule_version", "decision", "outcome", "reason", "changed",
                    "cast_first", "cast_widened", "details", "actor", "at",
                    "reverted_at", "reverted_by")


def list_decisions(conn, *, decision: str | None = None, rule_id: str | None = None,
                   outcome: str | None = None, video_id: str | None = None,
                   changed_only: bool = False, conflicts_only: bool = False,
                   offset: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    """The decision history, newest first, narrowed by the usual questions."""
    clauses, params = [], []
    if decision:
        target = str(decision).strip().lower()
        if target not in DECISIONS:
            raise ValueError(f"Unknown decision: {decision!r}")
        clauses.append("decision = %s")
        params.append(target)
    if outcome:
        target = str(outcome).strip().lower()
        if target not in OUTCOMES:
            raise ValueError(f"Unknown outcome: {outcome!r}")
        clauses.append("outcome = %s")
        params.append(target)
    if rule_id:
        clauses.append("rule_id = %s")
        params.append(str(rule_id).strip())
    if video_id:
        clauses.append("video_id = %s")
        params.append(str(video_id))
    if changed_only:
        clauses.append("changed")
    if conflicts_only:
        clauses.append("details->>'conflict' = 'true'")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend((max(1, min(int(limit), 500)), max(0, int(offset))))
    rows = conn.execute(
        "SELECT " + ", ".join(DECISION_COLUMNS) + " FROM automation_decisions" + where +
        " ORDER BY at DESC, decision_id DESC LIMIT %s OFFSET %s", tuple(params)).fetchall()
    records = []
    for row in rows:
        record = dict(zip(DECISION_COLUMNS, row, strict=True))
        record["details"] = _json(record["details"])
        records.append(record)
    return records


def attention_digest(conn, *, hours: int = 24, limit: int = 20) -> dict[str, Any]:
    """Only what a person actually has to look at, grouped by the same problem.

    Everything else - deferred claims, closed claims, applied writes - is work the
    automation already did, and the panel shows it as a number instead of a row.
    """
    window = max(1, min(int(hours), 8760))
    grouped = conn.execute(
        "SELECT rule_id, decision, count(*), count(DISTINCT video_id),"
        "       max(at), (array_agg(proposal_id ORDER BY at DESC))[1]"
        " FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        "   AND ((decision = 'review' AND NOT (outcome = 'closed'"
        "         AND details->>'policy_archived' = 'true')) OR outcome = 'failed')"
        "   AND reverted_at IS NULL"
        " GROUP BY rule_id, decision ORDER BY count(*) DESC LIMIT %s",
        (window, max(1, min(int(limit), 100))),
    ).fetchall()
    conflicts = conn.execute(
        "SELECT count(*) FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        "   AND details->>'conflict' = 'true' AND reverted_at IS NULL",
        (window,),
    ).fetchone()[0]
    failed = conn.execute(
        "SELECT count(*) FROM automation_decisions"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s) AND outcome = 'failed'",
        (window,),
    ).fetchone()[0]
    return {
        "since_hours": window,
        "items": [{"rule_id": str(row[0]), "decision": str(row[1]), "decisions": int(row[2]),
                   "films": int(row[3] or 0), "last_at": row[4],
                   "sample_proposal_id": row[5]} for row in grouped],
        "conflicts": int(conflicts),
        "failed": int(failed),
        "needs_attention": bool(grouped),
    }

# --------------------------------------------------------------------------- #
# Catalog failures: a counted fate instead of a log line
# --------------------------------------------------------------------------- #

#: :mod:`common.catalog_audit` counts a failing check and logs it, and the count is gone the
#: moment the next run replaces the report. A damage that names a film can be given a fate in
#: this journal: one row per ``(video_id, cause)``, saying what the film is missing and what
#: the automation will not do about it. Nothing here writes the catalog, and nothing here
#: asks a person for a decision - the rows are history, not work.
CATALOG_FATE_KIND = "catalog_failure"
CATALOG_FATE_ACTOR = "catalog-fate"
CATALOG_FATE_RELEASER = "catalog-fate:closed"

#: One rule id per cause, so ``cause`` is part of the *indexed* predicate
#: (``automation_decisions_rule`` on ``rule_id``, ``automation_decisions_video`` on
#: ``video_id``) rather than a key buried in ``details`` that every question would have to
#: scan the journal to read. These ids are deliberately absent from :data:`RULES`: they are
#: not switches an operator turns and not evaluations of a claim, and every rule the engine
#: ships has to be classified in :mod:`common.automation_attention`, which this module does
#: not own.
CATALOG_FATE_RULE_IDS = {
    "identity_split": "defer.catalog_identity_split",
    "credit_unclaimed": "defer.catalog_credit_unclaimed",
}
CATALOG_FATE_CAUSES = tuple(CATALOG_FATE_RULE_IDS)

#: The class a fate is filed under, and what a person is told. A fate row carries no
#: ``proposal_id``, no ``automation_proposal_state`` row and ``changed = false``, so it
#: cannot join the queue the panel reads: a catalog failure waits for the catalog to change,
#: exactly like the source fates :mod:`common.external_metadata` files.
CATALOG_FATE_CLASS = "waiting"
CATALOG_FATE_STEPS = {
    "identity_split": (
        "a credit on this film answers to two identities, and the automation does not choose"
        " which person was meant",
        "merge or separate the identities; the film stays watchable either way"),
    "credit_unclaimed": (
        "a credit on this film names nobody the catalogue claims, so no profile page holds it",
        "add the profile or correct the credit; nothing is written on its own"),
}

#: How many films one cause may hold open at once. The journal is append-only, so an
#: unbounded per-film fate for a damage that sits on hundreds of films is the "hundreds of
#: rows for one outage" the first attempt was refused for; the ceiling keeps the rows
#: proportional and reports the rest as skipped instead of dropping them quietly.
CATALOG_FATE_MAX_OPEN = 25
CATALOG_FATE_BATCH = 10
CATALOG_FATE_DETAIL_NAMES = 4
CATALOG_FATE_NOTE_MAX = 160
CATALOG_FATE_NOTE_TAIL = "; no write, no proposal, no reviewer"
#: Where each cause's pass stopped, so the next run resumes behind that film instead of
#: rereading the head of the population. At most one entry per cause is remembered, so the
#: row cannot grow with the catalog.
CATALOG_FATE_CURSOR_KEY = "catalog_audit_fate_after"
CATALOG_FATE_CURSOR_CAUSES = max(1, len(CATALOG_FATE_RULE_IDS))
#: How many films one read of the unresolved view names, whatever the row count says.
CATALOG_FATE_SAMPLE_FILMS = 6


def _fate_checks() -> dict[str, str]:
    """Which audit check stands behind each cause, read from the audit's own table."""
    from common import catalog_audit

    return {cause: check for check, cause in catalog_audit.FATE_CAUSES.items()}


def _decode_catalog_fate_cursors(value: Any) -> dict[str, str]:
    if not isinstance(value, str):
        return {}
    try:
        body = json.loads(value)
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    return {cause: str(body[cause]) for cause in CATALOG_FATE_RULE_IDS
            if isinstance(body.get(cause), str) and body[cause]}


def catalog_fate_cursors(conn) -> dict[str, str]:
    """Every stored fate-pass position; absent or unreadable is no position at all."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = %s",
                           (CATALOG_FATE_CURSOR_KEY,)).fetchone()
    except Exception:
        return {}
    return _decode_catalog_fate_cursors(row[0] if row is not None else None)


def catalog_fate_cursor(conn, cause: str) -> str:
    """The film id this cause's next pass resumes behind; ``""`` is the head."""
    return catalog_fate_cursors(conn).get(str(cause or "")) or ""


def _write_catalog_fate_cursors(conn, cursors: dict[str, str]) -> None:
    keep = [(cause, cursors[cause]) for cause in CATALOG_FATE_CAUSES
            if cursors.get(cause)][:CATALOG_FATE_CURSOR_CAUSES]
    conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s)"
                 " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                 (CATALOG_FATE_CURSOR_KEY, json.dumps(dict(keep), ensure_ascii=False)))


def _store_catalog_fate_cursor(conn, cause: str, video_id: str) -> None:
    if not str(video_id or ""):
        return
    cursors = catalog_fate_cursors(conn)
    cursors[cause] = str(video_id)
    _write_catalog_fate_cursors(conn, cursors)


def _forget_catalog_fate_cursor(conn, cause: str) -> None:
    cursors = catalog_fate_cursors(conn)
    if cause not in cursors:
        return
    cursors.pop(cause, None)
    _write_catalog_fate_cursors(conn, cursors)


def open_catalog_fate(conn, *, video_id: str, cause: str) -> dict[str, Any] | None:
    """The fate row this film and this cause already hold open, if there is one.

    Asked with the two indexed columns and nothing else - no ``details->>`` predicate - so
    one question costs one indexed lookup whatever the journal holds.
    """
    rule_id = CATALOG_FATE_RULE_IDS.get(str(cause or ""))
    if rule_id is None or not str(video_id or ""):
        return None
    row = conn.execute(
        "SELECT decision_id, at FROM automation_decisions"
        " WHERE video_id = %s AND rule_id = %s AND reverted_at IS NULL"
        " ORDER BY at DESC, decision_id DESC LIMIT 1",
        (str(video_id), rule_id)).fetchone()
    return None if row is None else {"decision_id": int(row[0]), "at": row[1]}


def open_catalog_fate_rows(conn, *, cause: str) -> int:
    """How many films this cause holds open right now."""
    rule_id = CATALOG_FATE_RULE_IDS.get(str(cause or ""))
    if rule_id is None:
        return 0
    row = conn.execute("SELECT count(*) FROM automation_decisions"
                       " WHERE rule_id = %s AND reverted_at IS NULL", (rule_id,)).fetchone()
    return int(row[0] or 0)


def _catalog_fate_details(cause: str, subject: dict[str, Any], *, reported: int,
                          audit_at: str, recheck_seconds: int) -> dict[str, Any]:
    names = [str(one) for one in subject.get("names") or ()]
    step = CATALOG_FATE_STEPS[cause][0]
    return {
        "cause": cause, "check": _fate_checks()[cause], "class": CATALOG_FATE_CLASS,
        "reported": int(reported), "audit_generated_at": audit_at,
        "names": names[:CATALOG_FATE_DETAIL_NAMES], "name_count": len(names),
        "recheck_seconds": int(recheck_seconds),
        "note": (f"{cause}: {step} ({len(names)} credit name(s) on this film)"
                 f"{CATALOG_FATE_NOTE_TAIL}")[:CATALOG_FATE_NOTE_MAX],
    }


def _catalog_fate_reason(cause: str, reported: int) -> str:
    step, action = CATALOG_FATE_STEPS[cause]
    return (f"Catalog audit filed this as a failure on one film: {step}. It waits for the"
            f" catalog to change and is re-audited on the next pass"
            f" ({reported} group(s) reported); {action}.")


def _insert_catalog_fate(conn, *, subject: dict[str, Any], cause: str, reported: int,
                         audit_at: str, recheck_seconds: int) -> int:
    row = conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id,"
        " rule_version, decision, outcome, reason, changed, details, actor)"
        " VALUES (NULL, %s, %s, %s, 1, 'defer', 'closed', %s, false, %s::jsonb, %s)"
        " RETURNING decision_id",
        (str(subject["video_id"]), CATALOG_FATE_KIND, CATALOG_FATE_RULE_IDS[cause],
         _catalog_fate_reason(cause, reported)[:500],
         json.dumps(_catalog_fate_details(cause, subject, reported=reported,
                                          audit_at=audit_at,
                                          recheck_seconds=recheck_seconds),
                    sort_keys=True, ensure_ascii=False, default=str),
         CATALOG_FATE_ACTOR)).fetchone()
    return 0 if row is None else int(row[0])


def _file_catalog_fate_cause(conn, cause: str, *, reported: int, batch: int,
                             max_open: int, dry_run: bool, audit_at: str,
                             recheck_seconds: int) -> dict[str, Any]:
    """One cause's page of films: file what is new, step past what is already named."""
    from common import catalog_audit

    before = catalog_fate_cursor(conn, cause)
    size = max(1, min(int(batch), catalog_audit.MAX_SUBJECT_LIMIT))
    subjects = catalog_audit.failure_subjects(conn, cause=cause, after=before, limit=size)
    reserved = open_catalog_fate_rows(conn, cause=cause)
    entry = {"cause": cause, "rule_id": CATALOG_FATE_RULE_IDS[cause],
             "check": _fate_checks()[cause], "reported": int(reported),
             "scanned": len(subjects), "filed": 0, "planned": 0, "already": 0,
             "skipped": 0, "cursor": {"before": before, "after": before}}
    for subject in subjects:
        if open_catalog_fate(conn, video_id=str(subject["video_id"]), cause=cause):
            entry["already"] += 1
            continue
        if reserved >= max_open:
            entry["skipped"] += 1
            continue
        reserved += 1
        if dry_run:
            entry["planned"] += 1
            continue
        if _insert_catalog_fate(conn, subject=subject, cause=cause, reported=reported,
                                audit_at=audit_at, recheck_seconds=recheck_seconds):
            entry["filed"] += 1
    if not dry_run:
        # A full page is stepped over so the next pass starts behind it; a short or empty
        # page returns the pass to the head, because rows that settled leave the selection
        # by themselves and a film earlier in the keyset must not wait for a manual reset.
        if len(subjects) >= size and subjects:
            _store_catalog_fate_cursor(conn, cause, str(subjects[-1]["video_id"]))
        else:
            _forget_catalog_fate_cursor(conn, cause)
        entry["cursor"]["after"] = catalog_fate_cursor(conn, cause)
    entry["open_rows"] = open_catalog_fate_rows(conn, cause=cause)
    entry["ceiling"] = int(max_open)
    entry["ceiling_hit"] = entry["skipped"] > 0 or entry["open_rows"] >= int(max_open)
    entry["class"] = CATALOG_FATE_CLASS
    entry["retry"] = {"recheck_seconds": int(recheck_seconds),
                      "step": "re-audited by the next catalog audit pass"}
    entry["skip_step"] = CATALOG_FATE_STEPS[cause][1] if entry["ceiling_hit"] else ""
    return entry


def file_catalog_fates(conn, *, report: dict[str, Any] | None = None,
                       batch: int = CATALOG_FATE_BATCH,
                       max_open: int = CATALOG_FATE_MAX_OPEN,
                       dry_run: bool = False) -> dict[str, Any]:
    """Turn a failing catalog audit into counted fates, one film at a time.

    Idempotent by ``(video_id, cause)``: a film that already holds an open fate for this
    cause is stepped past, so ten passes over the same damage cost the same rows as one.
    Bounded per cause by ``max_open``, and what the ceiling refuses is reported as skipped.
    ``dry_run`` reads everything and writes nothing, the cursors included. Nothing here ever
    sets ``reverted_at``: a fate stops being open when a person closes it or a repair pass
    files the change - never because a counter happened to read zero on a later run.
    """
    from common import catalog_audit

    if report is None:
        report = catalog_audit.build_report(conn)
    counts = catalog_audit.failing_counts(report)
    recheck = int(getattr(catalog_audit, "DEFAULT_MAX_AGE_HOURS", 48)) * 3600
    audit_at = str(report.get("generated_at") or "")
    entries = []
    for cause in catalog_audit.tracked_causes(report):
        if cause not in CATALOG_FATE_RULE_IDS:
            continue
        entries.append(_file_catalog_fate_cause(
            conn, cause, reported=int(counts.get(cause) or 0), batch=batch,
            max_open=max_open, dry_run=bool(dry_run), audit_at=audit_at,
            recheck_seconds=recheck))
    out = {"dry_run": bool(dry_run), "failing": int(report.get("failing") or 0),
           "causes": entries,
           "filed": sum(int(one["filed"]) for one in entries),
           "planned": sum(int(one["planned"]) for one in entries),
           "skipped": sum(int(one["skipped"]) for one in entries),
           "changed": False}
    out["line"] = catalog_fate_line(out)
    return out


def catalog_fate_line(summary: dict[str, Any]) -> str:
    """The log line a failing audit now ends with: a fate per cause, and its ceiling.

    ``summary_line`` says a check failed; this says what became of it, so the worker log
    answers "what happened to those two failures" without a database query.
    """
    entries = summary.get("causes") or []
    if not entries:
        if not summary.get("failing"):
            return "catalog fate: nothing to track"
        return "catalog fate: no failing check names a film"
    parts = [f"{one['cause']} filed={one['filed']} open={one['open_rows']}/{one['ceiling']}"
             f" skipped={one['skipped']}" for one in entries]
    head = f"catalog fate: {summary['failing']} check(s)"
    if summary.get("dry_run"):
        head += f" would file {summary.get('planned', 0)}"
    return f"{head} ({'; '.join(parts)})"


def unresolved_catalog_fates(conn, *,
                             max_open: int = CATALOG_FATE_MAX_OPEN) -> dict[str, Any]:
    """Which catalog failures are still unresolved, read from the journal alone.

    The tracking side of the audit: an operator asks this instead of digging through last
    night's log line. It counts the open rows per cause, the films they name and how long the
    oldest has waited, and it closes nothing - reading a state is not a way to change it.
    """
    causes = []
    for cause in CATALOG_FATE_CAUSES:
        row = conn.execute(
            "SELECT count(*), count(DISTINCT video_id), min(at), max(at),"
            f"       (array_agg(video_id ORDER BY at))[1:{CATALOG_FATE_SAMPLE_FILMS}]"
            " FROM automation_decisions WHERE rule_id = %s AND reverted_at IS NULL",
            (CATALOG_FATE_RULE_IDS[cause],)).fetchone()
        open_rows = int(row[0] or 0) if row else 0
        causes.append({"cause": cause, "rule_id": CATALOG_FATE_RULE_IDS[cause],
                       "open_rows": open_rows,
                       "films": int(row[1] or 0) if row else 0,
                       "oldest_at": row[2] if row else None,
                       "last_at": row[3] if row else None,
                       "sample_video_ids": [str(one) for one in (row[4] or ())] if row else [],
                       "ceiling": int(max_open),
                       "needs_operator": open_rows >= int(max_open)})
    return {"causes": causes,
            "open_rows": sum(int(one["open_rows"]) for one in causes)}


def close_catalog_fate(conn, *, video_id: str, cause: str,
                       actor: str = "operator", reason: str = "") -> dict[str, Any]:
    """Withdraw one film's fate by hand: the only way a fate row stops being open.

    Deliberately unreachable from :func:`file_catalog_fates`. A later audit that stops
    counting the damage leaves the row exactly as it was - that would be the automatic
    "resolved" nobody asked for, and it would hide the fact that the catalog was broken while
    a counter moved. ``reverted_by`` names who asked, which is what separates an override
    from a journal row that aged out.
    """
    key = str(video_id or "").strip()
    if not key:
        raise ValueError("a video id is required to close a fate")
    found = open_catalog_fate(conn, video_id=key, cause=cause)
    if found is None:
        return {"closed": 0, "video_id": key, "cause": str(cause or "")}
    stamp = f"{CATALOG_FATE_RELEASER}:{str(actor or 'operator')[:80]}"
    cur = conn.execute(
        "UPDATE automation_decisions SET reverted_at = CURRENT_TIMESTAMP, reverted_by = %s"
        " WHERE decision_id = %s AND reverted_at IS NULL",
        (stamp[:120], int(found["decision_id"])))
    return {"closed": int(getattr(cur, "rowcount", 0) or 0), "video_id": key,
            "cause": str(cause or ""), "decision_id": int(found["decision_id"]),
            "reason": str(reason or "")[:CATALOG_FATE_NOTE_MAX]}
