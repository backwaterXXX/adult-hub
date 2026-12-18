"""The shared proposal queue: one claim, one row, one decision trail.

Sources disagree about what a proposal *is* - a cast claim has a performer, a scene
match has a diff of metadata, a duplicate pair has two films - so the shape stays the
same and the difference lives in ``payload``. Three rules make it usable as one queue:

* one live proposal per claim (``dedupe_key``), so a re-run refreshes instead of
  stacking a second row beside the first;
* a new claim about the same subject supersedes the pending claim it contradicts, and
  the superseded row stays in history;
* a claim a reviewer rejected or skipped is not queued again by a re-run - the
  decision belongs to the person, so only withdrawing it re-opens the claim;
* every status change writes an event with the actor and the time, because the queue
  is only trustworthy if it can answer "who decided this, and when".
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any
from uuid import uuid4

STATUSES = ("pending", "approved", "rejected", "skipped", "withdrawn", "superseded")
LIVE_STATUSES = ("pending",)

_COLUMNS = ("proposal_id", "kind", "video_id", "performer_id", "source", "source_ref",
            "payload", "evidence", "confidence", "status", "dedupe_key", "created_at",
            "updated_at", "decided_at", "decided_by", "applied_at", "applied_by",
            "superseded_by")
# A reviewer recognises a film by its title; the provider id is an implementation
# detail that the queue only carries to link back to the row.
_QUEUE_COLUMNS = (*_COLUMNS, "video_title")


# The kinds this queue understands, and what a source is allowed to claim with
# each: a cast claim names a performer, a scene match points at a diff. The
# registry is seeded by migration 0042 and re-seeded on demand, so a truncated or
# half-restored database cannot turn every claim into an unknown kind.
KINDS = (
    {"kind": "cast", "subject": "video", "apply_path": "apply_approved_cast",
     "human_only": True},
    {"kind": "performer_name", "subject": "video", "apply_path": "apply_performer_name",
     "human_only": True},
    {"kind": "metadata", "subject": "video", "apply_path": "apply_metadata",
     "human_only": True},
    # A duplicate merge that could not reconcile two casts files this instead of
    # picking a winner: the merge already kept the surviving film's cast, and the
    # approval is what adds the names the duplicates claimed.
    {"kind": "duplicate_cast", "subject": "video", "apply_path": "apply_duplicate_cast",
     "human_only": True},
)


class UnknownKind(ValueError):
    """A proposal kind that the registry does not know."""


def ensure_kinds(conn) -> None:
    """Make the registry rows exist without overwriting an edited one."""
    for entry in KINDS:
        conn.execute(
            "INSERT INTO proposal_kinds (kind, subject, apply_path, human_only)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (kind) DO NOTHING",
            (entry["kind"], entry["subject"], entry["apply_path"], entry["human_only"]),
        )


def claim_text(kind: str, payload: dict[str, Any] | None) -> str:
    """One spelling for a claim, so spacing and case are not a new question.

    A claim filed by two runs of the same source often differs only in whitespace or
    capitalisation. Hashing the raw text made those look like different claims: the
    queue asked a person the same question again, and the rejection they had already
    given no longer covered it. The *name* is what they decided; its spelling is not.
    """
    body = payload or {}
    if kind in ("cast", "performer_name", "alias"):
        text = str(body.get("performer_name") or body.get("candidate")
                   or body.get("normalized") or "")
    elif kind == "metadata":
        text = json.dumps(body.get("changes") or {}, sort_keys=True, default=str)
    else:
        text = json.dumps(body, sort_keys=True, default=str)
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def rejected_claim(conn, *, kind: str, video_id: str | None, performer_id: str | None,
                   payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """A person's rejection of the same claim, whatever its spelling.

    Looks past ``dedupe_key`` on purpose: the key hashes the text as it arrived, so a
    re-worded claim has a different one. A decision a person made is about the film
    and the name, and it must survive the source's formatting.
    """
    rows = conn.execute(
        "SELECT proposal_id, status, decided_by, payload FROM video_proposals"
        " WHERE kind = %s AND video_id IS NOT DISTINCT FROM %s"
        "   AND performer_id IS NOT DISTINCT FROM %s AND status IN ('rejected', 'skipped')"
        " ORDER BY updated_at DESC, proposal_id LIMIT 25",
        (kind, video_id, performer_id),
    ).fetchall()
    wanted = claim_text(kind, payload)
    if kind in ("cast", "performer_name", "alias") and not wanted:
        return None
    for proposal_id, status, decided_by, stored in rows:
        if is_non_human_actor(decided_by):
            # Automation/policy closure of the same claim is not a person's answer;
            # only a human decision permanently suppresses a re-run.
            continue
        body = stored
        if isinstance(body, (str, bytes)):
            try:
                body = json.loads(body)
            except ValueError:
                body = {}
        if claim_text(kind, body if isinstance(body, dict) else {}) == wanted:
            return {"proposal_id": str(proposal_id), "status": str(status),
                    "decided_by": decided_by}
    return None


def dedupe_key(kind: str, *, video_id: str | None, performer_id: str | None,
               claim: dict[str, Any] | None = None) -> str:
    """A stable identity for one claim, so the same claim cannot appear twice."""
    body = json.dumps({"kind": kind, "video": video_id or "", "performer": performer_id or "",
                       "claim": claim or {}}, sort_keys=True, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


POLICY_ACTOR_PREFIX = "policy:"


def is_policy_actor(actor: Any) -> bool:
    """Whether an actor marks a policy decision rather than a human rejection."""
    return str(actor or "").startswith(POLICY_ACTOR_PREFIX)


def is_non_human_actor(actor: Any) -> bool:
    """Automation/policy decisions never replace a person's rejection."""
    value = str(actor or "")
    return value.startswith("automation:") or is_policy_actor(value)


def policy_actor(rule_id: str, token: str) -> str:
    """The actor stored on a policy archive; the token makes re-filing comparable."""
    from common.automation_attention import POLICY_VERSION

    return f"{POLICY_ACTOR_PREFIX}{POLICY_VERSION}:{rule_id}:{token}"


def parse_policy_actor(actor: Any) -> tuple[int, str, str] | None:
    """Return ``(policy_version, rule_id, token)`` from a policy actor, or None."""
    text = str(actor or "")
    if not is_policy_actor(text):
        return None
    parts = text.split(":", 3)
    if len(parts) != 4:
        return None
    try:
        version = int(parts[1])
    except (TypeError, ValueError):
        return None
    return version, parts[2], parts[3]


def _rules_epoch(conn) -> int:
    """The current automation-rules epoch, or zero when the registry is absent."""
    try:
        from common.automation import RULES_EPOCH_SQL

        row = conn.execute("SELECT " + RULES_EPOCH_SQL).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def policy_closure_token(conn, *, kind: str, video_id: str | None,
                         performer_id: str | None, payload: dict[str, Any] | None,
                         evidence: dict[str, Any] | None, confidence: Any,
                         source: str | None, source_ref: str | None) -> str:
    """Fingerprint the claim and the rule environment that produced a policy closure.

    The fingerprint is deliberately based on the question asked, its evidence and the
    rules epoch.  A repeated sync of the same claim has the same token and stays
    archived; new evidence, a changed claim, or a rule/version change gets a new token
    and can be evaluated again.  Human rejections are handled separately and are
    never invalidated by this token.
    """
    from common.automation_attention import POLICY_VERSION

    body_payload = payload or {}
    if kind in ("cast", "performer_name", "alias"):
        claim_material: Any = claim_text(kind, body_payload)
    else:
        claim_material = body_payload
    body = {
        "policy_version": int(POLICY_VERSION),
        "rules_epoch": _rules_epoch(conn),
        "kind": str(kind or ""),
        "video_id": str(video_id or ""),
        "performer_id": str(performer_id or ""),
        "claim": claim_material,
        "evidence": evidence or {},
        "confidence": confidence,
        "source": str(source or ""),
        "source_ref": str(source_ref or ""),
    }
    serialized = json.dumps(body, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _decode_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _record_policy_event(conn, proposal_id: str, action: str, from_status: str,
                         to_status: str, actor: str, note: str | None) -> None:
    conn.execute(
        "INSERT INTO video_proposal_events"
        " (proposal_id, action, from_status, to_status, actor, note)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (proposal_id, action, from_status, to_status, actor, note),
    )


def archive_policy_proposal(conn, *, proposal_id: str, rule_id: str, token: str,
                           batch_id: str | None = None,
                           actor: str = "policy") -> bool:
    """Archive an optional suggestion as policy history, not a human rejection."""
    row = conn.execute(
        "SELECT status, decided_by FROM video_proposals WHERE proposal_id = %s FOR UPDATE",
        (str(proposal_id),),
    ).fetchone()
    if row is None:
        return False
    status, decided_by = str(row[0]), row[1]
    if status not in ("pending", "skipped"):
        return False
    if status == "skipped" and not is_policy_actor(decided_by):
        return False
    archived_by = policy_actor(rule_id, token)
    if status == "skipped" and str(decided_by or "") == archived_by:
        return False
    conn.execute(
        "UPDATE video_proposals SET status = 'skipped', decided_at = CURRENT_TIMESTAMP,"
        " decided_by = %s, updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
        (archived_by, str(proposal_id)),
    )
    if status == "pending":
        from common.automation_attention import POLICY_VERSION

        note_body = {"rule_id": str(rule_id), "policy_version": int(POLICY_VERSION),
                     "token": token}
        if batch_id:
            note_body["batch_id"] = str(batch_id)
        _record_policy_event(
            conn, str(proposal_id), "policy_archived", "pending", "skipped",
            str(actor)[:120] or "policy",
            json.dumps(note_body, sort_keys=True, default=str),
        )
    return True


def reopen_policy_proposal(conn, proposal_id: str, *, actor: str = "policy",
                           note: str | None = None) -> bool:
    """Put a policy-archived suggestion back into evaluation without touching human rows."""
    row = conn.execute(
        "SELECT status, decided_by FROM video_proposals WHERE proposal_id = %s FOR UPDATE",
        (str(proposal_id),),
    ).fetchone()
    if row is None or str(row[0]) != "skipped" or not is_policy_actor(row[1]):
        return False
    conn.execute(
        "UPDATE video_proposals SET status = 'pending', decided_at = NULL, decided_by = NULL,"
        " applied_at = NULL, applied_by = NULL, updated_at = CURRENT_TIMESTAMP"
        " WHERE proposal_id = %s",
        (str(proposal_id),),
    )
    _record_policy_event(conn, str(proposal_id), "policy_reopened", "skipped", "pending",
                         str(actor)[:120] or "policy", note)
    return True


def _reopen_with_claim(conn, proposal_id: str, *, key: str, payload: dict[str, Any],
                       evidence: dict[str, Any], confidence: float | None, source: str,
                       source_ref: str | None, actor: str, note: str | None) -> dict[str, Any]:
    conn.execute(
        "UPDATE video_proposals SET dedupe_key = %s, payload = %s::jsonb,"
        " evidence = %s::jsonb, confidence = %s, source = %s, source_ref = %s,"
        " status = 'pending', decided_at = NULL, decided_by = NULL,"
        " applied_at = NULL, applied_by = NULL, updated_at = CURRENT_TIMESTAMP"
        " WHERE proposal_id = %s",
        (key, json.dumps(payload), json.dumps(evidence), confidence, source, source_ref,
         str(proposal_id)),
    )
    _record_policy_event(conn, str(proposal_id), "policy_reopened", "skipped", "pending",
                         str(actor)[:120] or "pipeline", note)
    return {"proposal_id": str(proposal_id), "status": "pending", "created": False,
            "reopened": True, "superseded": []}


def _knowledge(conn, kind: str) -> tuple:
    row = conn.execute(
        "SELECT subject, human_only FROM proposal_kinds WHERE kind = %s", (kind,)
    ).fetchone()
    if row is None:
        raise UnknownKind(f"Unknown proposal kind: {kind}")
    return str(row[0]), bool(row[1])


def _record_event(conn, proposal_id: str, action: str, from_status: str | None,
                  to_status: str, actor: str | None, note: str | None) -> None:
    conn.execute(
        "INSERT INTO video_proposal_events"
        " (proposal_id, action, from_status, to_status, actor, note)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (proposal_id, action, from_status, to_status, actor, note),
    )


def _row(conn_row, columns: tuple[str, ...] = _COLUMNS) -> dict[str, Any]:
    record = dict(zip(columns, conn_row, strict=True))
    for field in ("payload", "evidence"):
        if isinstance(record.get(field), (str, bytes)):
            try:
                record[field] = json.loads(record[field])
            except ValueError:
                record[field] = {}
    return record


def _supersede_rivals(conn, *, kind: str, source: str, key: str,
                      video_id: str | None, actor: str) -> list[str]:
    if not source:
        return []
    rivals = conn.execute(
        "SELECT proposal_id FROM video_proposals"
        " WHERE kind = %s AND source = %s AND status = 'pending' AND dedupe_key <> %s"
        "   AND video_id IS NOT DISTINCT FROM %s",
        (kind, source, key, video_id),
    ).fetchall()
    for (rival_id,) in rivals:
        conn.execute(
            "UPDATE video_proposals SET status = 'superseded',"
            " updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s AND status = 'pending'",
            (str(rival_id),),
        )
        _record_event(conn, str(rival_id), "superseded", "pending", "superseded",
                      actor, f"replaced by a new {source} claim")
    return [str(rival[0]) for rival in rivals]


def _refresh_pending_claim(conn, proposal_id: str, *, payload: dict[str, Any],
                           evidence: dict[str, Any], confidence: Any, source: str,
                           source_ref: str | None, rival_ids: list[str]) -> dict[str, Any]:
    conn.execute(
        "UPDATE video_proposals SET payload = %s::jsonb, evidence = %s::jsonb,"
        " confidence = %s, source = %s, source_ref = %s, updated_at = CURRENT_TIMESTAMP"
        " WHERE proposal_id = %s",
        (json.dumps(payload), json.dumps(evidence), confidence, source, source_ref,
         proposal_id),
    )
    return {"proposal_id": proposal_id, "status": "pending", "created": False,
            "superseded": rival_ids}


def _policy_claim_result(conn, *, stored_id: str, stored_by: Any,
                         kind: str, video_id: str | None, performer_id: str | None,
                         key: str, payload: dict[str, Any], evidence: dict[str, Any],
                         confidence: Any, source: str, source_ref: str | None,
                         actor: str, rival_ids: list[str]) -> dict[str, Any] | None:
    parsed = parse_policy_actor(stored_by)
    stored_rule = parsed[1] if parsed else "review.identity_assignment"
    token = policy_closure_token(
        conn, kind=kind, video_id=video_id, performer_id=performer_id,
        payload=payload, evidence=evidence, confidence=confidence, source=source,
        source_ref=source_ref)
    if policy_actor(stored_rule, token) == str(stored_by or ""):
        return {"proposal_id": str(stored_id), "status": "skipped", "created": False,
                "suppressed": True, "policy_archived": True, "superseded": rival_ids}
    reopened = _reopen_with_claim(
        conn, str(stored_id), key=key, payload=payload, evidence=evidence,
        confidence=confidence, source=source, source_ref=source_ref, actor=actor,
        note="new claim fingerprint or rule version reopened a policy archive")
    reopened["superseded"] = rival_ids
    return reopened


def _resolve_decided_claim(conn, *, kind: str, video_id: str | None,
                           performer_id: str | None, key: str, payload: dict[str, Any],
                           evidence: dict[str, Any], confidence: Any, source: str,
                           source_ref: str | None, actor: str,
                           rival_ids: list[str]) -> dict[str, Any] | None:
    decided = conn.execute(
        "SELECT proposal_id, status, decided_by FROM video_proposals"
        " WHERE dedupe_key = %s AND status IN ('rejected', 'skipped')"
        " ORDER BY updated_at DESC LIMIT 1", (key,),
    ).fetchone()
    if decided is None:
        return None
    decided_id, decided_status, decided_by = str(decided[0]), str(decided[1]), decided[2]
    if not is_policy_actor(decided_by):
        return {"proposal_id": decided_id, "status": decided_status, "created": False,
                "suppressed": True, "superseded": rival_ids}
    return _policy_claim_result(
        conn, stored_id=decided_id, stored_by=decided_by, kind=kind, video_id=video_id,
        performer_id=performer_id, key=key, payload=payload, evidence=evidence,
        confidence=confidence, source=source, source_ref=source_ref, actor=actor,
        rival_ids=rival_ids)


def _resolve_reworded_policy(conn, *, kind: str, video_id: str | None,
                             performer_id: str | None, key: str, payload: dict[str, Any],
                             evidence: dict[str, Any], confidence: Any, source: str,
                             source_ref: str | None, actor: str,
                             rival_ids: list[str]) -> dict[str, Any] | None:
    wanted_text = claim_text(kind, payload)
    if kind not in ("cast", "performer_name", "alias") or not wanted_text:
        return None
    policy_rows = conn.execute(
        "SELECT proposal_id, decided_by, payload FROM video_proposals"
        " WHERE kind = %s AND video_id IS NOT DISTINCT FROM %s"
        "   AND performer_id IS NOT DISTINCT FROM %s AND status = 'skipped'"
        "   AND decided_by LIKE %s ORDER BY updated_at DESC LIMIT 25",
        (kind, video_id, performer_id, POLICY_ACTOR_PREFIX + "%"),
    ).fetchall()
    for stored_id, stored_by, stored_payload in policy_rows:
        if claim_text(kind, _decode_json(stored_payload)) != wanted_text:
            continue
        return _policy_claim_result(
            conn, stored_id=str(stored_id), stored_by=stored_by, kind=kind,
            video_id=video_id, performer_id=performer_id, key=key, payload=payload,
            evidence=evidence, confidence=confidence, source=source,
            source_ref=source_ref, actor=actor, rival_ids=rival_ids)
    return None


def upsert_proposal(conn, *, kind: str, source: str, video_id: str | None = None,
                    performer_id: str | None = None, payload: dict[str, Any] | None = None,
                    evidence: dict[str, Any] | None = None,
                    confidence: float | None = None, source_ref: str | None = None,
                    claim: dict[str, Any] | None = None, exclusive: bool = False,
                    actor: str = "pipeline") -> dict[str, Any]:
    """File a claim, refreshing the live row for it or superseding a rival one.

    ``exclusive`` says the source names at most one winner for this film, so a new
    claim from it replaces the pending one it contradicts. Sources that name
    several people - a film with three cast members - leave the flag off: their
    claims are different claims and have to wait side by side.

    Returns ``suppressed: True`` when a person already rejected or skipped the claim.
    A policy archive is refreshed only when its fingerprint or the rule epoch
    changed; the reviewer's decision is never reopened by a rerun.
    """
    ensure_kinds(conn)
    subject, _human_only = _knowledge(conn, kind)
    if subject == "video" and not video_id:
        raise ValueError("A video-scoped proposal needs a video")
    if confidence is not None and not 0.0 <= float(confidence) <= 1.0:
        raise ValueError("Confidence must be between 0 and 1")
    key = dedupe_key(kind, video_id=video_id, performer_id=performer_id, claim=claim)
    payload, evidence = dict(payload or {}), dict(evidence or {})
    rival_ids = (_supersede_rivals(conn, kind=kind, source=source, key=key,
                                   video_id=video_id, actor=actor) if exclusive else [])
    existing = conn.execute(
        "SELECT proposal_id FROM video_proposals WHERE dedupe_key = %s AND status = 'pending'",
        (key,),
    ).fetchone()
    if existing is not None:
        return _refresh_pending_claim(
            conn, str(existing[0]), payload=payload, evidence=evidence,
            confidence=confidence, source=source, source_ref=source_ref,
            rival_ids=rival_ids)
    common_args = {
        "kind": kind, "video_id": video_id, "performer_id": performer_id, "key": key,
        "payload": payload, "evidence": evidence, "confidence": confidence,
        "source": source, "source_ref": source_ref, "actor": actor,
        "rival_ids": rival_ids,
    }
    refused = rejected_claim(conn, kind=kind, video_id=video_id,
                             performer_id=performer_id, payload=payload)
    if refused is not None:
        return {"proposal_id": refused["proposal_id"], "status": refused["status"],
                "created": False, "suppressed": True, "superseded": rival_ids}
    result = (_resolve_decided_claim(conn, **common_args)
              or _resolve_reworded_policy(conn, **common_args))
    if result is not None:
        return result
    proposal_id = uuid4().hex
    conn.execute(
        "INSERT INTO video_proposals"
        " (proposal_id, kind, video_id, performer_id, source, source_ref, payload, evidence,"
        "  confidence, status, dedupe_key)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, 'pending', %s)",
        (proposal_id, kind, video_id, performer_id, source, source_ref, json.dumps(payload),
         json.dumps(evidence), confidence, key),
    )
    _record_event(conn, proposal_id, "created", None, "pending", actor, None)
    return {"proposal_id": proposal_id, "status": "pending", "created": True,
            "superseded": rival_ids}


def decide_proposal(conn, proposal_id: str, *, status: str, actor: str = "reviewer",
                    note: str | None = None) -> bool:
    """Move a pending proposal to a decision; returns False when it was not pending."""
    target = str(status or "").strip().lower()
    if target not in ("approved", "rejected", "skipped", "withdrawn"):
        raise ValueError("A decision is approved, rejected, skipped or withdrawn")
    row = conn.execute(
        "SELECT status FROM video_proposals WHERE proposal_id = %s FOR UPDATE",
        (proposal_id,),
    ).fetchone()
    if row is None or str(row[0]) != "pending":
        return False
    conn.execute(
        "UPDATE video_proposals SET status = %s, decided_at = CURRENT_TIMESTAMP,"
        " decided_by = %s, updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
        (target, actor, proposal_id),
    )
    _record_event(conn, proposal_id, target, "pending", target, actor, note)
    return True


def revert_proposal(conn, proposal_id: str, *, actor: str = "reviewer",
                    note: str | None = None) -> str | None:
    """Return a decided proposal to the queue; returns the status it came back from."""
    row = conn.execute(
        "SELECT status FROM video_proposals WHERE proposal_id = %s FOR UPDATE",
        (proposal_id,),
    ).fetchone()
    if row is None:
        return None
    previous = str(row[0])
    if previous in ("pending", "superseded"):
        return None
    conn.execute(
        "UPDATE video_proposals SET status = 'pending', decided_at = NULL, decided_by = NULL,"
        " applied_at = NULL, applied_by = NULL, updated_at = CURRENT_TIMESTAMP"
        " WHERE proposal_id = %s",
        (proposal_id,),
    )
    _record_event(conn, proposal_id, "reverted", previous, "pending", actor, note)
    return previous


class NotApplicable(ValueError):
    """This kind has no writer yet, so approving it changes nothing."""


def _cast_writer(*, conn, row: dict[str, Any], actor: str,
                 dry_run: bool) -> dict[str, Any]:
    """Add one approved cast claim to the film, and only ever add.

    The cast is a list of names a person can read and edit by hand; this writes
    through the same parser and the same catalogue lookup the cast queue uses, so
    a claim from either queue lands identically. A name the catalogue does not
    know is reported instead of written: an unresolvable performer on a film is
    worse than a proposal still waiting.
    """
    import json as _json

    from common.video_cast_proposals import _cast_names, _catalog_name

    video_id = row.get("video_id")
    if not video_id:
        raise ValueError("A cast proposal without a film cannot be applied")
    payload = row.get("payload") or {}
    name = _catalog_name(conn, row.get("performer_id"), payload.get("performer_name") or "")
    if name is None:
        return {"changed": False, "reason": "unknown_performer", "video_id": video_id}
    video = conn.execute(
        "SELECT performers FROM videos WHERE id = %s" + ("" if dry_run else " FOR UPDATE"),
        (video_id,),
    ).fetchone()
    if video is None:
        return {"changed": False, "reason": "unknown_video", "video_id": video_id}
    current = _cast_names(video[0])
    present = {existing.casefold() for existing in current}
    in_cast = name.casefold() in present
    cast = current if in_cast else current + [name]
    if not dry_run:
        if not in_cast:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (_json.dumps(cast, ensure_ascii=False), video_id))
        conn.execute(
            "UPDATE video_proposals SET applied_at = clock_timestamp(), applied_by = %s,"
            " updated_at = clock_timestamp() WHERE proposal_id = %s",
            (actor, row["proposal_id"]),
        )
        _record_event(conn, row["proposal_id"], "applied", "approved", "approved", actor,
                      "already in cast" if in_cast else f"added {name} to the cast")
    return {"changed": not in_cast, "reason": "already_in_cast" if in_cast else "applied",
            "video_id": video_id, "cast": cast, "performer_name": name}


def _metadata_writer(*, conn, row: dict[str, Any], actor: str,
                     dry_run: bool) -> dict[str, Any]:
    """Queue one approved metadata change through the revision-checked writer.

    A metadata proposal carries the fields it would change and the revision it was
    written against. The change therefore goes through the same queue and the same
    check the metadata editor uses, instead of writing fields directly: a film
    whose metadata moved on since the proposal was filed is reported as stale
    rather than overwritten.

    ``already_current`` is a fact about the film, not about the revision: when every
    proposed field already holds the proposed value, the claim is true and nothing
    is queued.
    """
    from common.video_metadata import (
        MetadataValidationError,
        load_metadata_state,
        resolve_metadata,
        validate_override_patch,
    )

    video_id = row.get("video_id")
    if not video_id:
        raise ValueError("A metadata proposal without a film cannot be applied")
    payload = row.get("payload") or {}
    try:
        normalized, resets = validate_override_patch(payload.get("changes") or {},
                                                     payload.get("reset_fields") or ())
    except MetadataValidationError as exc:
        return {"changed": False, "reason": "invalid_change", "detail": str(exc),
                "video_id": video_id}
    if not normalized and not resets:
        return {"changed": False, "reason": "nothing_to_change", "video_id": video_id}

    state = load_metadata_state(conn, video_id)
    if state is None:
        return {"changed": False, "reason": "unknown_video", "video_id": video_id}
    next_overrides = dict(state["overrides"])
    next_overrides.update(normalized)
    for field in resets:
        next_overrides.pop(field, None)
    after = resolve_metadata(state["source"], next_overrides)
    current = state["metadata"]
    fields = {field: {"before": current.get(field), "after": after.get(field)}
              for field in (*normalized.keys(), *resets)}
    unchanged = all(entry["before"] == entry["after"] for entry in fields.values())

    expected = payload.get("expected_revision")
    stale = not isinstance(expected, int) or int(expected) != int(state["revision"])
    if unchanged:
        outcome = {"changed": False, "reason": "already_current", "video_id": video_id,
                   "fields": fields}
    elif stale:
        outcome = {"changed": False, "reason": "stale_revision", "video_id": video_id,
                   "revision": state["revision"], "expected_revision": expected,
                   "fields": fields}
    elif dry_run:
        outcome = {"changed": True, "reason": "would_queue", "video_id": video_id,
                   "fields": fields}
    else:
        from common.job_queue import enqueue_jobs

        # The job and the stamp on the proposal commit together: a queued write
        # whose proposal still looks untouched would be offered a second time.
        [job_id] = enqueue_jobs(conn, [("metadata_update", {
            "video_id": video_id,
            "expected_revision": int(state["revision"]),
            "changes": normalized,
            "reset_fields": resets,
        })])
        conn.execute(
            "UPDATE video_proposals SET applied_at = clock_timestamp(), applied_by = %s,"
            " updated_at = clock_timestamp() WHERE proposal_id = %s",
            (actor, row["proposal_id"]),
        )
        _record_event(conn, row["proposal_id"], "applied", "approved", "approved", actor,
                      f"queued metadata_update {job_id}")
        outcome = {"changed": True, "reason": "queued", "video_id": video_id,
                   "job_id": job_id, "fields": fields}

    # A claim about the film that the film already satisfies, or one the film has
    # moved past, is decided: it is stamped so the queue stops offering it, without
    # pretending anything was written.
    if not dry_run and outcome["reason"] in {"already_current", "stale_revision"}:
        conn.execute(
            "UPDATE video_proposals SET applied_at = clock_timestamp(), applied_by = %s,"
            " updated_at = clock_timestamp() WHERE proposal_id = %s",
            (actor, row["proposal_id"]),
        )
        _record_event(conn, row["proposal_id"], "applied", "approved", "approved", actor,
                      f"nothing queued: {outcome['reason']}")
    return outcome


def _flatten_name(value: str) -> str:
    """The catalogue's single normalization: fold accents, case and separators."""
    from common.performer_catalog import normalize_name

    return normalize_name(str(value or ""))


def _catalog_names_for_claim(conn, performer_id: str | None, claim_text: str) -> tuple[str | None, int]:
    """Resolve one claimed name to the catalogue spelling, if the catalogue has it.

    Returns the name and how many distinct catalogue spellings answered the claim.
    The cast on a film is a list of names, so the catalogue is what makes a name
    resolvable; a claim nobody there answers is reported instead of written. A
    name the merges renamed resolves to the spelling the cast uses now, otherwise
    approving a claim would write back the spelling a merge replaced.
    """
    from common.performer_alias_names import alias_map, canonical_name, canonical_names

    if performer_id:
        row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s",
                           (str(performer_id),)).fetchone()
        name = str(row[0]).strip() if row else ""
        if name:
            name = canonical_name(name, alias_map(conn))
        return (name or None), (1 if name else 0)
    normalized = _flatten_name(claim_text)
    if not normalized:
        return None, 0
    from common.automation import catalog_name_matches_sql

    rows = conn.execute(
        "SELECT DISTINCT c.name FROM performer_catalog AS c"
        f" WHERE {catalog_name_matches_sql('c.name', '%s')}"
        " UNION"
        " SELECT DISTINCT c.name FROM performer_catalog_aliases AS a"
        " JOIN performer_catalog AS c ON c.id = a.performer_id"
        " WHERE a.approved AND a.normalized = %s",
        (claim_text, normalized),
    ).fetchall()
    names = canonical_names(
        sorted({str(row[0]).strip() for row in rows if str(row[0] or "").strip()}),
        alias_map(conn))
    names.sort()
    if len(names) == 1:
        return names[0], 1
    return None, len(names)


def _performer_name_writer(*, conn, row: dict[str, Any], actor: str,
                           dry_run: bool) -> dict[str, Any]:
    """Add one approved name claim to the film's cast - only when it resolves.

    A name a caption claims is not a cast entry until the catalogue confirms it:
    an unresolvable performer on a film is worse than a proposal still waiting, so
    an unknown or ambiguous name is reported and stays in the queue. The write only
    ever adds, and the same name in a different spelling is not added twice.
    """
    import json as _json

    from common.video_cast_proposals import _cast_names

    video_id = row.get("video_id")
    if not video_id:
        raise ValueError("A name proposal without a film cannot be applied")
    payload = row.get("payload") or {}
    claim_text = str(payload.get("candidate") or payload.get("normalized") or "").strip()
    name, answers = _catalog_names_for_claim(conn, row.get("performer_id"), claim_text)
    if not name:
        return {"changed": False,
                "reason": "unknown_performer" if not answers else "ambiguous_catalog_name",
                "video_id": video_id, "claim": claim_text, "candidates": answers}

    video = conn.execute(
        "SELECT performers FROM videos WHERE id = %s" + ("" if dry_run else " FOR UPDATE"),
        (video_id,),
    ).fetchone()
    if video is None:
        return {"changed": False, "reason": "unknown_video", "video_id": video_id}
    current = _cast_names(video[0])
    present = {_flatten_name(existing) for existing in current}
    already = _flatten_name(name) in present
    cast = current if already else current + [name]
    if not dry_run:
        if not already:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (_json.dumps(cast, ensure_ascii=False), video_id))
        conn.execute(
            "UPDATE video_proposals SET applied_at = clock_timestamp(), applied_by = %s,"
            " updated_at = clock_timestamp() WHERE proposal_id = %s",
            (actor, row["proposal_id"]),
        )
        _record_event(conn, row["proposal_id"], "applied", "approved", "approved", actor,
                      "already in cast" if already else f"added {name} to the cast")
    return {"changed": not already,
            "reason": "already_in_cast" if already else "applied",
            "video_id": video_id, "cast": cast, "performer_name": name}


def _extend_manual_cast(conn, video_id: str, claimed: list[str], *,
                        dry_run: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """Add claimed names to a hand-written cast list, and report what was added.

    A ``performers`` override is what the panel shows and what the next metadata
    resolution writes back to the film, so an approval has to reach it too - adding
    the name to the film alone would be undone by the next resolve.
    """
    import json as _json

    from common.cast_merge import cast_names, flatten_name

    row = conn.execute(
        "SELECT fields FROM video_metadata_overrides WHERE video_id = %s"
        + ("" if dry_run else " FOR UPDATE"),
        (video_id,),
    ).fetchone()
    if row is None:
        return None, []
    fields = row[0]
    if isinstance(fields, (str, bytes)):
        fields = _json.loads(fields)
    fields = dict(fields or {})
    if "performers" not in fields:
        return fields, []
    manual = cast_names(fields.get("performers"))
    known = {flatten_name(name) for name in manual}
    extra = [name for name in claimed if flatten_name(name) not in known]
    if extra:
        fields["performers"] = [*manual, *extra]
    return fields, extra


def _duplicate_cast_writer(*, conn, row: dict[str, Any], actor: str,
                           dry_run: bool) -> dict[str, Any]:
    """Add the names a merge could not reconcile - only after a person agreed.

    The merge already kept the surviving film's cast, so this writer is the other
    half of the pair: approving the exception says the duplicate's names belong on
    the film too. It only ever adds, and it extends a hand-written cast list for
    the film when one exists, because the next metadata resolution would otherwise
    drop the names again.
    """
    import json as _json

    from common.cast_merge import cast_names, flatten_name, unique_names

    video_id = row.get("video_id")
    if not video_id:
        raise ValueError("A duplicate cast proposal without a film cannot be applied")
    payload = row.get("payload") or {}
    claimed = unique_names([*(payload.get("withheld") or []),
                            *(payload.get("candidate_cast") or [])])
    if not claimed:
        return {"changed": False, "reason": "nothing_to_add", "video_id": video_id}
    video = conn.execute(
        "SELECT performers FROM videos WHERE id = %s" + ("" if dry_run else " FOR UPDATE"),
        (video_id,),
    ).fetchone()
    if video is None:
        return {"changed": False, "reason": "unknown_video", "video_id": video_id}
    current = cast_names(video[0])
    present = {flatten_name(name) for name in current}
    added = [name for name in claimed if flatten_name(name) not in present]
    cast = [*current, *added]
    override_fields, override_added = _extend_manual_cast(conn, video_id, claimed,
                                                          dry_run=dry_run)
    if not dry_run:
        if added:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (_json.dumps(cast, ensure_ascii=False), video_id))
        if override_added:
            conn.execute(
                "UPDATE video_metadata_overrides SET fields = %s,"
                " revision = revision + 1, updated_at = CURRENT_TIMESTAMP"
                " WHERE video_id = %s",
                (_json.dumps(override_fields, ensure_ascii=False), video_id),
            )
        conn.execute(
            "UPDATE video_proposals SET applied_at = clock_timestamp(), applied_by = %s,"
            " updated_at = clock_timestamp() WHERE proposal_id = %s",
            (actor, row["proposal_id"]),
        )
        _record_event(conn, row["proposal_id"], "applied", "approved", "approved", actor,
                      f"added {len(added)} duplicate cast name(s)")
    return {"changed": bool(added or override_added),
            "reason": "applied" if added or override_added else "already_in_cast",
            "video_id": video_id, "added": added, "cast": cast,
            "manual_cast_extended": override_added}


_WRITERS = {"apply_approved_cast": _cast_writer, "apply_metadata": _metadata_writer,
            "apply_performer_name": _performer_name_writer,
            "apply_duplicate_cast": _duplicate_cast_writer}


def apply_proposal(conn, proposal_id: str, *, actor: str = "reviewer",
                   dry_run: bool = False) -> dict[str, Any]:
    """Turn an approval into the change it promised - the deliberate step.

    Approving says a person believes the claim; this is the only function that
    writes the consequence. It refuses anything that is not approved, does nothing
    twice, and reports a kind whose writer does not exist yet instead of guessing
    at one.
    """
    row = conn.execute(
        "SELECT " + ", ".join(_COLUMNS) + " FROM video_proposals"
        " WHERE proposal_id = %s" + ("" if dry_run else " FOR UPDATE"),
        (str(proposal_id),),
    ).fetchone()
    if row is None:
        return {"changed": False, "reason": "not_found"}
    record = _row(row)
    if record.get("applied_at") is not None:
        return {"changed": False, "reason": "already_applied", "video_id": record["video_id"]}
    if str(record.get("status")) != "approved":
        return {"changed": False, "reason": "not_approved", "video_id": record["video_id"]}
    registry = conn.execute("SELECT apply_path FROM proposal_kinds WHERE kind = %s",
                            (str(record["kind"]),)).fetchone()
    writer = _WRITERS.get(str(registry[0])) if registry else None
    if writer is None:
        raise NotApplicable(
            f"No writer for proposal kind {record['kind']!r} yet; approving it changes nothing")
    result = writer(conn=conn, row=record, actor=str(actor)[:120] or "reviewer",
                    dry_run=dry_run)
    result["proposal_id"] = str(proposal_id)
    result["kind"] = str(record["kind"])
    result["mode"] = "dry_run" if dry_run else "apply"
    return result


# The claim a proposal repeats across films, as a SQL expression per kind: a
# caption that names a studio proposes the same "performer" for every film of that
# studio, so the reviewer has to be able to reject the name once instead of a few
# thousand times. A kind without an expression here is not grouped.
GROUP_EXPRESSIONS = {
    "performer_name": ("coalesce(nullif(p.payload->>'normalized', ''),"
                       " nullif(p.payload->>'candidate', ''), '')"),
    "cast": "coalesce(nullif(p.payload->>'performer_name', ''), p.performer_id, '')",
    # A metadata claim is identified by the record it came from, not by the diff:
    # one external record proposes the same change to one film.
    "metadata": "coalesce(nullif(p.evidence->>'external_id', ''), p.proposal_id)",
}
GROUP_LIMIT = 10_000


def _group_expression(kind: str) -> str:
    key = str(kind or "").strip().lower()
    expression = GROUP_EXPRESSIONS.get(key)
    if expression is None:
        raise ValueError(f"Proposals of kind {kind!r} are not grouped")
    return expression


def list_proposal_groups(conn, *, kind: str = "performer_name", status: str = "pending",
                         source: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """The queue collapsed to one row per repeated claim, largest first.

    The count is what makes the queue reviewable at this scale: 8 420 waiting
    names are 2 239 claims, and one of them covers two thousand films.
    """
    target = str(status or "pending").strip().lower()
    if target not in STATUSES:
        raise ValueError(f"Unknown proposal status: {target}")
    expression = _group_expression(kind)
    clauses = ["p.kind = %s", "p.status = %s"]
    params: list[Any] = [str(kind).strip().lower(), target]
    if source:
        clauses.append("p.source = %s")
        params.append(str(source).strip())
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(
        f"SELECT {expression} AS claim, count(*) AS proposals,"
        " count(DISTINCT p.video_id) AS videos, array_agg(DISTINCT p.source) AS sources,"
        " min(p.created_at) AS first_created, max(p.created_at) AS last_created,"
        " min(p.proposal_id) AS sample_proposal_id"
        " FROM video_proposals p WHERE " + " AND ".join(clauses) +
        " GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT %s",
        tuple(params),
    ).fetchall()
    return [{"kind": str(kind).strip().lower(), "claim": str(row[0]), "proposals": int(row[1]),
             "videos": int(row[2]), "sources": [str(value) for value in (row[3] or [])],
             "first_created": row[4], "last_created": row[5],
             "sample_proposal_id": str(row[6])} for row in rows]


def decide_proposal_group(conn, *, kind: str, claim: str, status: str,
                          actor: str = "reviewer", note: str | None = None) -> dict[str, Any]:
    """Decide every waiting proposal that makes the same claim, in one step.

    The rows are locked and decided one by one through ``decide_proposal``, so each
    film keeps its own event and its own history: a bulk decision is faster to
    make, not less accountable. ``status="pending"`` withdraws the decision from
    every decided proposal in the group.
    """
    expression = _group_expression(kind)
    target = str(status or "").strip().lower()
    key = str(claim or "")
    name = str(kind).strip().lower()
    if target == "pending":
        selected = conn.execute(
            f"SELECT p.proposal_id FROM video_proposals p WHERE p.kind = %s AND p.status IN"
            f" ('approved', 'rejected', 'skipped') AND {expression} = %s LIMIT %s FOR UPDATE",
            (name, key, GROUP_LIMIT),
        ).fetchall()
        changed = sum(1 for (proposal_id,) in selected
                      if revert_proposal(conn, str(proposal_id), actor=actor, note=note))
    else:
        if target not in ("approved", "rejected", "skipped"):
            raise ValueError("A group decision is approved, rejected, skipped or pending")
        selected = conn.execute(
            f"SELECT p.proposal_id FROM video_proposals p WHERE p.kind = %s AND p.status = 'pending'"
            f" AND {expression} = %s LIMIT %s FOR UPDATE",
            (name, key, GROUP_LIMIT),
        ).fetchall()
        changed = sum(1 for (proposal_id,) in selected
                      if decide_proposal(conn, str(proposal_id), status=target,
                                         actor=actor, note=note))
    return {"kind": name, "claim": key, "status": target,
            "proposals": len(selected), "changed": int(changed),
            "truncated": len(selected) >= GROUP_LIMIT}


def list_proposals(conn, *, kind: str | None = None, status: str | None = None,
                   video_id: str | None = None, source: str | None = None, offset: int = 0,
                   limit: int = 50) -> list[dict[str, Any]]:
    """The queue, newest first, optionally narrowed to one kind, status, film or source."""
    clauses, params = [], []
    if kind:
        clauses.append("p.kind = %s")
        params.append(str(kind).strip().lower())
    if status:
        target = str(status).strip().lower()
        if target not in STATUSES:
            raise ValueError(f"Unknown proposal status: {target}")
        clauses.append("p.status = %s")
        params.append(target)
    if video_id:
        clauses.append("p.video_id = %s")
        params.append(str(video_id))
    if source:
        clauses.append("p.source = %s")
        params.append(str(source).strip())
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend((max(1, min(int(limit), 500)), max(0, int(offset))))
    rows = conn.execute(
        "SELECT " + ", ".join(f"p.{column}" for column in _COLUMNS) + ", v.title, k.apply_path"
        " FROM video_proposals p LEFT JOIN videos v ON v.id = p.video_id"
        " LEFT JOIN proposal_kinds k ON k.kind = p.kind"
        + where + " ORDER BY p.created_at DESC LIMIT %s OFFSET %s",
        tuple(params),
    ).fetchall()
    proposals = []
    for row in rows:
        record = _row(row, (*_QUEUE_COLUMNS, "apply_path"))
        # Whether applying this kind writes anything is a property of the registry,
        # so the panel asks the queue instead of keeping its own list of kinds.
        record["has_writer"] = str(record.pop("apply_path") or "") in _WRITERS
        proposals.append(record)
    return proposals


def proposal_stats(conn, *, hours: int = 168) -> dict[str, Any]:
    """How much is waiting, per kind and status, in the last ``hours``."""
    window = max(1, min(int(hours), 8760))
    totals = conn.execute(
        "SELECT count(*) FILTER (WHERE status = 'pending'),"
        "       count(*) FILTER (WHERE status = 'approved'),"
        "       count(*) FILTER (WHERE status = 'rejected'),"
        "       count(*) FILTER (WHERE status = 'skipped'),"
        "       count(*) FILTER (WHERE status = 'superseded'),"
        "       count(DISTINCT video_id)"
        " FROM video_proposals"
        " WHERE created_at > CURRENT_TIMESTAMP - make_interval(hours => %s)",
        (window,),
    ).fetchone()
    by_kind = conn.execute(
        "SELECT kind, status, count(*) FROM video_proposals"
        " WHERE created_at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        " GROUP BY kind, status ORDER BY kind, status",
        (window,),
    ).fetchall()
    history = conn.execute(
        "SELECT action, count(*) FROM video_proposal_events"
        " WHERE at > CURRENT_TIMESTAMP - make_interval(hours => %s)"
        " GROUP BY action ORDER BY count(*) DESC",
        (window,),
    ).fetchall()
    return {
        "since_hours": window,
        "totals": {"pending": int(totals[0]), "approved": int(totals[1]),
                   "rejected": int(totals[2]), "skipped": int(totals[3]),
                   "superseded": int(totals[4]), "videos": int(totals[5])},
        "by_kind": [{"kind": row[0], "status": row[1], "proposals": int(row[2])}
                    for row in by_kind],
        "history": [{"action": row[0], "events": int(row[1])} for row in history],
    }
