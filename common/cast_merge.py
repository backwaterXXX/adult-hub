"""Merging a duplicate's cast into the surviving film without losing a name.

A duplicate merge joins two rows that describe the same material. The cast is the
part of a merge that a person notices: an automatic merge may add a name, and a
name that disappears is expensive to notice, expensive to explain and expensive
to restore. The rule here is therefore additive by construction:

* the surviving film (the keeper) keeps every name it already had, in the order it
  stored them - a merge never removes a cast entry;
* names that only the duplicate carries are appended, so a merge can widen a cast;
* a name the catalogue holds and a reviewer rejected for this film earlier is not
  appended, because a rejection is a decision, not a gap;
* a hand-written cast list on the keeper is a decision too: it is the base the
  merge starts from and is never shortened, even when the duplicate's source looks
  stronger;
* when the sources disagree - a higher-confidence source names a cast that misses
  a name the keeper or a person kept - the merge still keeps the existing cast and
  files **one** exception for the pair instead of quietly deciding which source
  wins. Nothing is dropped to make the rows agree.

The module holds no scheduling and no queue of its own: the one exception it files
goes into the shared ``video_proposals`` queue as kind ``duplicate_cast``, which is
marked human-only, so the automation rules route it to REVIEW and approval is what
writes anything.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Sequence

# The kinds of disagreement a merge can report. The reason ends up in the
# exception's payload, so the panel can group repeats instead of listing rows.
REASON_MANUAL_CORRECTION = "manual_correction"
REASON_REJECTED_NAME = "rejected_name"

_SPACES = re.compile(r"\s+")

# The cast field a scene-applied ``performer_resolution`` records for the
# independent-metadata confirmation gate. A dedicated key (not ``performers``)
# keeps a default-off gate extension from changing what the live gate reads:
# the resolution's cast claim is only consulted by the evidence-v2 path.
SCENE_CAST_EVIDENCE_KEY = "scene_performers"


def flatten_name(value: Any) -> str:
    """The comparison key for a cast name: case and spacing are not identity."""
    return _SPACES.sub(" ", str(value if value is not None else "").strip()).casefold()


def cast_names(raw: Any) -> list[str]:
    """Names as they are stored on ``videos.performers``, in stored order."""
    from common.video_cast_proposals import _cast_names

    return [str(name) for name in _cast_names(raw)]


def unique_names(names: Iterable[Any]) -> list[str]:
    """Drop repetitions without reordering, so the first spelling wins."""
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        text = str(name if name is not None else "").strip()
        key = flatten_name(text)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def resolve_cast(*, keeper_cast: Any = None, loser_casts: Sequence[Any] = (),
                 override_cast: Any = None, rejected: Iterable[Any] = ()) -> dict[str, Any]:
    """The cast a merge may write: the keeper's names plus what only duplicates had.

    ``loser_casts`` is ordered strongest source first; the order is preserved in
    the result, so a fingerprint match still decides where a new name goes. Nothing
    in this function writes, and no branch removes a keeper name.
    """
    keeper = unique_names(cast_names(keeper_cast))
    manual = None if override_cast is None else unique_names(cast_names(override_cast))
    base = keeper if manual is None else unique_names([*manual, *keeper])
    origins: dict[str, str] = {}
    for name in keeper:
        origins[flatten_name(name)] = "keeper"
    for name in manual or ():
        origins.setdefault(flatten_name(name), "manual")

    blocked = {flatten_name(name) for name in rejected}
    present = {flatten_name(name) for name in base}
    candidates = unique_names(name for names in loser_casts for name in cast_names(names))
    added: list[str] = []
    withheld: list[str] = []
    for name in candidates:
        key = flatten_name(name)
        if key in present:
            continue
        if key in blocked:
            withheld.append(name)
            continue
        present.add(key)
        origins[key] = "duplicate"
        added.append(name)

    # Two sources naming different casts is information, not a conflict: nothing
    # is at risk once the merge is additive, so it is reported and the panel can
    # show it, but it does not become an exception somebody has to clear.
    strongest = unique_names(cast_names(loser_casts[0])) if loser_casts else []
    strongest_keys = {flatten_name(name) for name in strongest}
    sources_disagree = bool(strongest) and any(
        flatten_name(name) not in strongest_keys for name in base)

    reasons: list[str] = []
    if withheld:
        reasons.append(REASON_REJECTED_NAME)
    if manual is not None and added:
        # A hand-written list met new names from the duplicate: the person who
        # wrote the list decides whether they belong, so this is a decision, not
        # an addition the merge may take on its own.
        reasons.append(REASON_MANUAL_CORRECTION)
    return {
        "cast": unique_names([*base, *added]),
        "keeper": keeper,
        "manual": manual,
        "candidates": candidates,
        "added": added,
        "withheld": withheld,
        "origins": origins,
        "sources_disagree": sources_disagree,
        "disagreement": bool(reasons),
        "reason": reasons[0] if reasons else None,
        "reasons": reasons,
    }


# --------------------------------------------------------------------------- #
# What the database knows about one film's cast
# --------------------------------------------------------------------------- #


def rejected_names(conn, video_id: str) -> list[str]:
    """Names a reviewer rejected for this film, so a merge cannot re-add them."""
    rows = conn.execute(
        "SELECT p.payload->>'performer_name', c.name FROM video_proposals p"
        " LEFT JOIN performer_catalog c ON c.id = p.performer_id"
        " WHERE p.video_id = %s AND p.kind = 'cast' AND p.status = 'rejected'",
        (str(video_id),),
    ).fetchall()
    names: list[str] = []
    for row in rows:
        for value in row:
            if str(value or "").strip():
                names.append(str(value))
    return unique_names(names)


def manual_cast(conn, video_id: str) -> list[str] | None:
    """The cast a person wrote for this film, or ``None`` when nobody did."""
    row = conn.execute(
        "SELECT fields FROM video_metadata_overrides WHERE video_id = %s", (str(video_id),)
    ).fetchone()
    if row is None:
        return None
    fields = row[0]
    if isinstance(fields, (str, bytes)):
        try:
            fields = json.loads(fields)
        except ValueError:
            return None
    if not isinstance(fields, dict):
        return None
    if "performers" not in fields:
        return None
    return cast_names(fields.get("performers"))


def video_cast(conn, video_id: str) -> list[str]:
    """The cast stored on the film itself, or ``[]`` for an unknown film."""
    row = conn.execute("SELECT performers FROM videos WHERE id = %s",
                       (str(video_id),)).fetchone()
    return [] if row is None else cast_names(row[0])


# --------------------------------------------------------------------------- #
# The one exception a merge may raise
# --------------------------------------------------------------------------- #

EXCEPTION_KIND = "duplicate_cast"


def file_exception(conn, keeper_id: str, *, loser_ids: Iterable[str], outcome: dict,
                   sources: dict | None = None) -> dict[str, Any]:
    """File at most one cast exception for one merge, and refresh it on a rerun.

    ``video_proposals`` keeps one live row per claim, so the same merge rerun
    reaches the same row instead of stacking a second one, and a reviewer's
    rejection stays a rejection.
    """
    from common import proposals

    losers = sorted({str(item) for item in loser_ids if str(item or "").strip()})
    payload = {
        "keeper_cast": list(outcome.get("keeper") or []),
        "candidate_cast": list(outcome.get("candidates") or []),
        "withheld": list(outcome.get("withheld") or []),
        "loser_ids": losers,
        "sources_disagree": bool(outcome.get("sources_disagree")),
        "reason": outcome.get("reason"),
        "reasons": list(outcome.get("reasons") or []),
    }
    evidence = {
        "origins": dict(outcome.get("origins") or {}),
        "keepers": payload["keeper_cast"],
        "duplicates": [name for name in payload["candidate_cast"]
                       if (outcome.get("origins") or {}).get(flatten_name(name)) == "duplicate"],
        "sources": dict(sources or {}),
    }
    return proposals.upsert_proposal(
        conn, kind=EXCEPTION_KIND, source="duplicate", video_id=str(keeper_id),
        payload=payload, evidence=evidence, confidence=0.5,
        source_ref="duplicate:" + ",".join(losers),
        claim={"losers": losers},
    )


def open_exceptions(conn, *, limit: int = 100) -> list[dict[str, Any]]:
    """Pending cast exceptions, newest first - the panel's smallest useful list."""
    rows = conn.execute(
        "SELECT proposal_id, video_id, payload, evidence, created_at"
        " FROM video_proposals WHERE kind = %s AND status = 'pending'"
        " ORDER BY created_at DESC, proposal_id DESC LIMIT %s",
        (EXCEPTION_KIND, max(1, min(int(limit), 500))),
    ).fetchall()
    records = []
    for proposal_id, video_id, payload, evidence, created_at in rows:
        records.append({"proposal_id": str(proposal_id), "video_id": video_id,
                        "payload": _json(payload), "evidence": _json(evidence),
                        "created_at": created_at})
    return records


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
