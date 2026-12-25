"""Attributing face-cast alias conflicts to identities instead of to any row.

The auto-cast gate refuses a performer whenever *another* active catalogue row
shares a name or an approved alias (``ambiguous_performer_alias``). Read in the
audit of 2026-12-24, most of those refusals were not ambiguities:

* RC1 the hit is never attributed, so the structural StashDB/FansDB twin of the
  very person being cast blocks the decision - the same identity colliding with
  itself;
* RC2 the synchronizers store each row's own canonical name as an approved
  alias, so a twin fires a *second*, independent-looking alias reason for the
  fact already reported by the name collision;
* RC3 ``flatten_name`` keeps token spaces while ``normalize_name`` glues, so a
  row named ``CarlaCruz`` matches the glued key of ``Carla Cruz`` and reads as a
  shared alias although the two rows never wrote the same string;
* RC4 one overlap on an unrelated row blocks the whole decision, even when the
  canonical row and its written keys are otherwise unique.

This module changes the *judgement*, not the detection. The SQL predicates are
the gate's own: the same name keys and the same alias key set, so no conflict
that blocks today can stop blocking because it went unseen. What is added is a
classification per hit and an attribution step:

* a hit that is only the twin's self-name alias stops counting as an
  independent reason (verdict-neutral: the name hit on the same row remains);
* with ``FACE_CAST_IDENTITY_LINK_EVIDENCE`` on, a hit on a row that has an
  operator-confirmed id-level link to the target is explained away; a row that
  merely *looks* similar, a proposed candidate, or a standing contradiction is
  not, so an unproven twin still blocks exactly as before;
* any unexplained hit keeps the block, and a truncated hit set fails closed.

Nothing here links rows by name: the evidence it consumes is the durable
``performer_identity_links`` record, whose candidates are acquired from
provider payloads and whose ``confirmed`` state only an actor can set.
"""

from __future__ import annotations

import os
from typing import Any

from common.cast_merge import flatten_name
from common.performer_alias_names import current_name
from common.performer_catalog import normalize_name
from common.performer_identity_links import (
    LINK_TABLE,
    load_link_state,
    table_exists,
)

# Default-off: turning link attribution on is an operator decision, and the
# flag is read per evaluation so a dry run can compare both verdicts in one pass.
IDENTITY_LINK_EVIDENCE_FLAG = "FACE_CAST_IDENTITY_LINK_EVIDENCE"

AMBIGUOUS_ERROR = "ambiguous_performer_alias"

KIND_NAME = "name_duplicate"
KIND_ALIAS_EXACT = "alias_exact"
KIND_ALIAS_NORMALIZED_ONLY = "alias_normalized_only"
KIND_ALIAS_SELF_NAME_MIRROR = "alias_self_name_mirror"
KIND_CONTRADICTION = "identity_contradiction"
KIND_TRUNCATED = "conflict_set_truncated"

#: Every kind a hit can be classified as, in reporting order.
CONFLICT_KINDS = (
    KIND_NAME, KIND_ALIAS_EXACT, KIND_ALIAS_NORMALIZED_ONLY,
    KIND_ALIAS_SELF_NAME_MIRROR, KIND_CONTRADICTION, KIND_TRUNCATED,
)

#: Rows per predicate before the hit set is considered too large to attribute;
#: truncation blocks (fail closed) rather than releasing an unseen conflict.
MAX_HITS_PER_PREDICATE = 25


def identity_link_evidence_enabled() -> bool:
    """True only when an operator opted into id-level link attribution."""
    raw = os.getenv(IDENTITY_LINK_EVIDENCE_FLAG)
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _casefold(text: Any) -> str:
    return str(text or "").strip().casefold()


def _glue(text: Any) -> str:
    return normalize_name(str(text or "")) or ""


def identity_keys(conn: Any, performer_id: str) -> dict[str, Any]:
    """The target's own key spaces, built exactly as the live gate builds them.

    ``alias_keys`` is the set the gate queries with and returns to its caller
    (``_has_rejected_claim`` depends on it), so its contents must not change.
    ``surfaces`` and ``glued`` are extra, read-only views used to tell a written
    alias apart from a collision produced by gluing.
    """
    row = conn.execute(
        "SELECT id, name, active FROM performer_catalog WHERE id = %s",
        (str(performer_id),),
    ).fetchone()
    if row is None or not bool(row[2]):
        return {"present": False, "err": "performer_inactive_or_missing"}
    raw_name = str(row[1] or "").strip()
    canonical = current_name(conn, raw_name) or raw_name
    if not canonical:
        return {"present": False, "err": "performer_name_missing"}

    alias_rows = conn.execute(
        "SELECT alias, normalized FROM performer_catalog_aliases "
        "WHERE performer_id = %s AND approved = TRUE",
        (str(performer_id),),
    ).fetchall()
    alias_keys = {flatten_name(canonical), flatten_name(raw_name)}
    surfaces = {canonical, raw_name}
    for alias, normalized in alias_rows:
        if alias:
            alias_keys.add(flatten_name(alias))
            surfaces.add(str(alias))
        if normalized:
            alias_keys.add(flatten_name(normalized))
    alias_keys.discard("")
    surfaces.discard("")
    return {
        "present": True,
        "err": None,
        "canonical": canonical,
        "raw_name": raw_name,
        "name_keys": [flatten_name(canonical), flatten_name(raw_name)],
        "alias_keys": alias_keys,
        "surfaces": {_casefold(s) for s in surfaces if _casefold(s)},
    }


def _name_hits(conn: Any, performer_id: str, name_keys: list[str]) -> tuple[list, bool]:
    rows = conn.execute(
        "SELECT id, name FROM performer_catalog "
        "WHERE active = TRUE AND id <> %s AND lower(btrim(name)) = ANY(%s) "
        "ORDER BY id LIMIT %s",
        (str(performer_id), name_keys, MAX_HITS_PER_PREDICATE + 1),
    ).fetchall()
    truncated = len(rows) > MAX_HITS_PER_PREDICATE
    return list(rows[:MAX_HITS_PER_PREDICATE]), truncated


def _alias_hits(conn: Any, performer_id: str, alias_keys: list[str]) -> tuple[list, bool]:
    rows = conn.execute(
        "SELECT a.performer_id, a.alias, a.normalized, c.name "
        "FROM performer_catalog_aliases a JOIN performer_catalog c ON c.id = a.performer_id "
        "WHERE c.active = TRUE AND a.approved = TRUE AND a.performer_id <> %s "
        "AND a.normalized = ANY(%s) ORDER BY a.performer_id, a.normalized LIMIT %s",
        (str(performer_id), alias_keys, MAX_HITS_PER_PREDICATE + 1),
    ).fetchall()
    truncated = len(rows) > MAX_HITS_PER_PREDICATE
    return list(rows[:MAX_HITS_PER_PREDICATE]), truncated


def classify_alias_hit(*, alias: Any, other_name: Any, name_hit: bool,
                       surfaces: set[str]) -> str:
    """Which fact does this alias row actually report?

    ``alias_self_name_mirror`` is deliberately narrow: it requires the other row
    to *also* be a name hit and the colliding alias to be that row's own name.
    Then the alias carries no information the name collision has not already
    reported, and folding it cannot change a verdict (the name hit stands).
    Anything wider is reported as an alias overlap, and only a collision the
    target itself wrote down counts as a shared alias.
    """
    written = _casefold(alias)
    if name_hit and written and (
            written == _casefold(other_name) or _glue(alias) == _glue(other_name)):
        return KIND_ALIAS_SELF_NAME_MIRROR
    if written and written in surfaces:
        return KIND_ALIAS_EXACT
    return KIND_ALIAS_NORMALIZED_ONLY


def _links_for(conn: Any, performer_id: str, use_links: bool) -> dict[str, set[str]]:
    if not use_links:
        return {"linked": set(), "contradicted": set(), "proposed": set()}
    return load_link_state(conn, performer_id)


def _partition_hits(hits: list[dict], links: dict[str, set[str]], enabled: bool) -> tuple[list, list]:
    blocking: list[dict[str, Any]] = []
    explained: list[dict[str, Any]] = []
    for hit in hits:
        peer = hit["other_row_id"]
        if hit["kind"] == KIND_ALIAS_SELF_NAME_MIRROR:
            hit["explained_by"] = "name_duplicate"
            explained.append(hit)
            continue
        if hit["kind"] in (KIND_TRUNCATED, KIND_CONTRADICTION):
            hit["explained_by"] = None
            blocking.append(hit)
            continue
        if enabled and peer and peer in links["linked"] and peer not in links["contradicted"]:
            hit["explained_by"] = "confirmed_identity_link"
            explained.append(hit)
            continue
        hit["explained_by"] = None
        blocking.append(hit)

    return blocking, explained


def evaluate_identity_conflicts(
    conn: Any, performer_id: str, *, use_links: bool | None = None,
) -> dict[str, Any]:
    """Every conflict hit on one catalogue row, attributed and classified.

    Returns the live gate's triple (``canonical``, ``alias_keys``, ``err``) plus
    the per-hit breakdown, so the writer, the dry-run port and the impact probe
    all read one implementation.
    """
    enabled = identity_link_evidence_enabled() if use_links is None else bool(use_links)
    keys = identity_keys(conn, performer_id)
    if not keys["present"]:
        return {"canonical": None, "alias_keys": set(), "err": keys["err"],
                "hits": [], "blocking_kinds": [], "explained_kinds": [],
                "released_kinds": [], "use_links": enabled,
                "aggregate": {"blocking": {}, "explained": {}, "rows_examined": 0,
                              "truncated": False, "links_consulted": 0,
                              "table_present": int(table_exists(conn, LINK_TABLE))}}

    name_rows, name_truncated = _name_hits(conn, performer_id, keys["name_keys"])
    bound = {_glue(keys["canonical"]), _glue(keys["raw_name"])}
    search = keys["alias_keys"] | (bound - {""}) if enabled else keys["alias_keys"]
    alias_rows, alias_truncated = _alias_hits(conn, performer_id, sorted(search))
    links = _links_for(conn, performer_id, enabled)
    name_row_ids = {str(row[0]) for row in name_rows}

    # An unrelated secondary alias may be ignored only by the video-aware
    # caller after it proves this exact id and the unique canonical credit.
    secondary_only = bool(enabled and alias_rows and not name_rows and not name_truncated
                          and not alias_truncated and "" not in bound
                          and keys["canonical"] == keys["raw_name"]
                          and table_exists(conn, LINK_TABLE))
    hits: list[dict[str, Any]] = []
    if name_truncated or alias_truncated:
        hits.append({"kind": KIND_TRUNCATED, "other_row_id": ""})
    for other_id, _other_name in name_rows:
        hits.append({"kind": KIND_NAME, "other_row_id": str(other_id)})
    hit_rows = {str(row[0]) for row in name_rows} | {str(row[0]) for row in alias_rows}
    for other_id, alias, _normalized, other_name in alias_rows:
        if (not _glue(alias) or not _glue(other_name) or not _normalized
                or bound.intersection({_glue(alias), _glue(other_name), _normalized})):
            secondary_only = False
        kind = classify_alias_hit(
            alias=alias, other_name=other_name, name_hit=str(other_id) in name_row_ids,
            surfaces=keys["surfaces"])
        hits.append({"kind": kind, "other_row_id": str(other_id)})
    for other_id in sorted(links["contradicted"]):
        # A confirmed "these are two people" claim turns the overlap into proof
        # of a real homonym, and it outranks any supporting link on that row.
        if other_id in hit_rows:
            hits.append({"kind": KIND_CONTRADICTION, "other_row_id": other_id})

    blocking, explained = _partition_hits(hits, links, enabled)

    def kinds(rows: list[dict[str, Any]]) -> list[str]:
        return sorted({row["kind"] for row in rows})

    released = [row for row in explained if row["explained_by"] == "confirmed_identity_link"]
    return {
        "canonical": keys["canonical"],
        "alias_keys": keys["alias_keys"],
        "err": AMBIGUOUS_ERROR if blocking else None,
        "secondary_only": secondary_only and not links["contradicted"],
        "hits": hits,
        "blocking_kinds": kinds(blocking),
        "explained_kinds": kinds(explained),
        "released_kinds": kinds(released),
        "use_links": enabled,
        "aggregate": {
            "blocking": _count_by_kind(blocking),
            "explained": _count_by_kind(explained),
            "rows_examined": len(name_rows) + len(alias_rows),
            "truncated": bool(name_truncated or alias_truncated),
            "links_consulted": len(links["linked"]) + len(links["contradicted"]),
            "table_present": int(table_exists(conn, LINK_TABLE)),
        },
    }


def _count_by_kind(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    return counts


def resolve_performer_identity(
    conn: Any, performer_id: str, *, use_links: bool | None = None,
) -> tuple[str | None, set[str], str | None]:
    """The gate's own triple: ``(canonical, alias_keys, error)``."""
    report = evaluate_identity_conflicts(conn, performer_id, use_links=use_links)
    return report["canonical"], report["alias_keys"], report["err"]
