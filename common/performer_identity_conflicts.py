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
* with ``FACE_CAST_BOUND_ALIAS_SCOPE`` on, a collision that involves neither the
  identifier this decision binds nor a human-asserted alias stops blocking - but
  only while the bound name belongs to exactly one active row, which is what
  "the identification is unambiguous" means here;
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

# Default-off twin of the above, for the second root cause. The alias test used to
# hand every approved alias of the target to the predicate, so a string the cast
# never writes could block the decision on a row the cast is not about either. With
# this flag on, a collision that involves neither the identifier the decision binds
# nor a human-asserted alias stops counting as an ambiguity.
BOUND_ALIAS_SCOPE_FLAG = "FACE_CAST_BOUND_ALIAS_SCOPE"

AMBIGUOUS_ERROR = "ambiguous_performer_alias"

KIND_NAME = "name_duplicate"
KIND_ALIAS_EXACT = "alias_exact"
KIND_ALIAS_NORMALIZED_ONLY = "alias_normalized_only"
KIND_ALIAS_SELF_NAME_MIRROR = "alias_self_name_mirror"
KIND_ALIAS_UNBOUND = "alias_unbound_overlap"
KIND_CONTRADICTION = "identity_contradiction"
KIND_TRUNCATED = "conflict_set_truncated"

#: Every kind a hit can be classified as, in reporting order.
CONFLICT_KINDS = (
    KIND_NAME, KIND_ALIAS_EXACT, KIND_ALIAS_NORMALIZED_ONLY,
    KIND_ALIAS_SELF_NAME_MIRROR, KIND_ALIAS_UNBOUND, KIND_CONTRADICTION,
    KIND_TRUNCATED,
)

#: Origins the provider synchronizers write (``sync/performer_catalog_sync.py``,
#: ``sync/fansdb_catalog_sync.py``). A collision on one of these is catalogue text
#: copied from two sources, not a claim about who a person is. Every other origin -
#: ``reviewed``, ``merge``, ``telegram_cast``, ``legacy``, ``manual`` or anything not
#: listed here - is somebody's decision and always keeps blocking, so the set is
#: deliberately small and fails closed.
SYNC_ALIAS_ORIGINS = frozenset({"stashdb", "fansdb"})

#: Rows per predicate before the hit set is considered too large to attribute;
#: truncation blocks (fail closed) rather than releasing an unseen conflict.
MAX_HITS_PER_PREDICATE = 25


def _flag(name: str) -> bool:
    raw = os.getenv(name)
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def identity_link_evidence_enabled() -> bool:
    """True only when an operator opted into id-level link attribution."""
    return _flag(IDENTITY_LINK_EVIDENCE_FLAG)


def bound_alias_scope_enabled() -> bool:
    """True only when an operator opted into scoping the alias test."""
    return _flag(BOUND_ALIAS_SCOPE_FLAG)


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
        "SELECT id, name, active, source, source_id FROM performer_catalog WHERE id = %s",
        (str(performer_id),),
    ).fetchone()
    if row is None or not bool(row[2]):
        return {"present": False, "err": "performer_inactive_or_missing"}
    raw_name = str(row[1] or "").strip()
    # The provider's own identity for this row, which is what a scene credit asserts.
    # Kept separate from ``id``: a catalogue primary key is a local detail, and a
    # release that compares one must compare the other, not the string form.
    source = str(row[3] or "").strip().casefold()
    source_id = str(row[4] or "").strip()
    canonical = current_name(conn, raw_name) or raw_name
    if not canonical:
        return {"present": False, "err": "performer_name_missing"}

    alias_rows = conn.execute(
        "SELECT alias, normalized, origin FROM performer_catalog_aliases "
        "WHERE performer_id = %s AND approved = TRUE",
        (str(performer_id),),
    ).fetchall()
    # The identifier this decision binds: the canonical and the written name, under
    # both normalizations the alias predicate can match against. A collision on any
    # other key is about a string the cast never uses. ``bound_keys`` is a *view* of
    # the key space used to classify a hit; it must never be fed to the predicate,
    # or the set of rows the gate looks at would change with it.
    bound_keys = {flatten_name(canonical), flatten_name(raw_name),
                  _glue(canonical), _glue(raw_name)}
    alias_keys = {flatten_name(canonical), flatten_name(raw_name)}
    surfaces = {canonical, raw_name}
    protected = {normalize_name(alias or "") for alias, _, origin in alias_rows
                 if origin not in SYNC_ALIAS_ORIGINS}
    for alias, normalized, _ in alias_rows:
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
        "source": source,
        "source_id": source_id,
        "name_keys": [flatten_name(canonical), flatten_name(raw_name)],
        "alias_keys": alias_keys,
        "bound_keys": {k for k in bound_keys if k},
        "protected": protected,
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
        "SELECT a.performer_id, a.alias, a.normalized, c.name, a.origin "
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


def _alias_hit_records(alias_rows: list, *, keys: dict[str, Any],
                       name_row_ids: set[str]) -> list[dict[str, Any]]:
    """Classify each alias row the predicate returned.

    ``bound`` answers "is this the identifier the decision writes?"; ``origin``
    answers "did a human claim this string as an identity?". Only a hit that is
    neither, on a synchronizer-written alias, is about text rather than identity.
    """
    records: list[dict[str, Any]] = []
    for other_id, alias, normalized, other_name, origin in alias_rows:
        kind = classify_alias_hit(
            alias=alias, other_name=other_name, name_hit=str(other_id) in name_row_ids,
            surfaces=keys["surfaces"])
        bound = (not _glue(alias) or not _glue(other_name) or not normalized
                 or _glue(alias) in keys["protected"]
                 or bool(keys["bound_keys"].intersection({normalized, _glue(alias), _glue(other_name)})))
        if (not bound and kind != KIND_ALIAS_SELF_NAME_MIRROR
                and str(origin or "") in SYNC_ALIAS_ORIGINS):
            kind = KIND_ALIAS_UNBOUND
        records.append({"kind": kind, "other_row_id": str(other_id), "bound": bound,
                        "alias_origin": str(origin or "")})
    return records


def _attribute_hits(hits: list[dict[str, Any]], *, links: dict[str, set[str]],
                    enabled: bool,
                    unambiguous: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the hits into the conflicts that block and the ones with a reason.

    A self-name mirror reports the same fact as the name duplicate it hangs off, so
    it never blocks on its own. Truncation and a confirmed contradiction always
    block: an unreadable hit set proves nothing, and "these are two people" is
    counter-evidence, not a release. An unbound collision is released only when the
    bound identifier is unique in the catalogue (``unambiguous``) and the operator
    opted into scoping; a link release needs a confirmed id-level record naming that
    exact row. Everything else keeps the block.
    """
    blocking: list[dict[str, Any]] = []
    explained: list[dict[str, Any]] = []
    for hit in hits:
        peer = hit["other_row_id"]
        if hit["kind"] == KIND_ALIAS_SELF_NAME_MIRROR:
            hit["explained_by"] = "name_duplicate"
            explained.append(hit)
        elif hit["kind"] in (KIND_TRUNCATED, KIND_CONTRADICTION):
            hit["explained_by"] = None
            blocking.append(hit)
        elif (enabled and peer and peer in links["linked"]
                and peer not in links["contradicted"]):
            hit["explained_by"] = "confirmed_identity_link"
            explained.append(hit)
        elif hit["kind"] == KIND_ALIAS_UNBOUND and unambiguous:
            hit["explained_by"] = "unbound_alias_sync_overlap"
            explained.append(hit)
        else:
            hit["explained_by"] = None
            blocking.append(hit)
    return blocking, explained


def _bound_identity_is_unique(hits: list[dict[str, Any]], *, truncated: bool) -> bool:
    """True when the identifier this decision writes belongs to exactly one row.

    The scoping release is only meaningful on top of that: if the canonical or
    written name collides, or the hit set could not be read in full, the identity is
    not unambiguous and an unrelated alias string stays a blocker.
    """
    if truncated:
        return False
    for hit in hits:
        if hit["kind"] == KIND_NAME:
            return False
        if hit["kind"] in (KIND_ALIAS_EXACT, KIND_ALIAS_NORMALIZED_ONLY,
                           KIND_ALIAS_SELF_NAME_MIRROR, KIND_CONTRADICTION,
                           KIND_TRUNCATED):
            return False
    return True


def _credit_binds_target(credit: Any, keys: dict) -> bool:
    """True when a scene credit names *this* row with the provider's own identifier.

    The name half is the existing condition and stays: the credited cast must spell
    the row's own canonical name. The id half is the point - a matching spelling is
    not an identity, so the provider that reported the credit must be this row's
    provider and the id it reported must be this row's provider id. Nothing is
    inferred from a name here, which is what keeps an enrichment that guessed a row
    from ever releasing a block.
    """
    if not isinstance(credit, dict):
        return False
    name = str(credit.get("name") or "")
    if name != keys["canonical"] or name != keys["raw_name"] or not _glue(name):
        return False
    provider = str(credit.get("provider") or "").strip().casefold()
    source_id = str(credit.get("source_id") or "").strip()
    return bool(provider and source_id and provider == keys["source"]
                and source_id == keys["source_id"])


def evaluate_identity_conflicts(
    conn: Any, performer_id: str, *, use_links: bool | None = None,
    use_scope: bool | None = None,
    exact_credit: dict | None = None,
) -> dict[str, Any]:
    """Every conflict hit on one catalogue row, attributed and classified.

    Returns the live gate's triple (``canonical``, ``alias_keys``, ``err``) plus the
    per-hit breakdown, so the writer, the dry-run port and the impact probe all read
    one implementation. ``use_links`` and ``use_scope`` override the two default-off
    flags for one evaluation, which is how the dry run reports both verdicts at once.
    ``exact_credit`` is the identity a provider payload credited this row with, as
    ``{"name", "provider", "source_id"}`` from
    :func:`face_cast_auto._exact_scene_credit`; a bare name, or an older plain string,
    is not an id-level credit and releases nothing.
    """
    enabled = identity_link_evidence_enabled() if use_links is None else bool(use_links)
    scoped = bound_alias_scope_enabled() if use_scope is None else bool(use_scope)
    keys = identity_keys(conn, performer_id)
    if not keys["present"]:
        return {"canonical": None, "alias_keys": set(), "err": keys["err"],
                "hits": [], "blocking_kinds": [], "explained_kinds": [],
                "released_kinds": [], "use_links": enabled, "use_scope": scoped,
                "aggregate": {"blocking": {}, "explained": {}, "rows_examined": 0,
                              "truncated": False, "links_consulted": 0,
                              "table_present": int(table_exists(conn, LINK_TABLE))}}

    name_rows, name_truncated = _name_hits(conn, performer_id, keys["name_keys"])
    search = keys["alias_keys"] | keys["bound_keys"] if enabled or scoped else keys["alias_keys"]
    alias_rows, alias_truncated = _alias_hits(conn, performer_id, sorted(search))
    links = _links_for(conn, performer_id, enabled)
    name_row_ids = {str(row[0]) for row in name_rows}

    hits: list[dict[str, Any]] = []
    if name_truncated or alias_truncated:
        hits.append({"kind": KIND_TRUNCATED, "other_row_id": "", "bound": False,
                     "alias_origin": ""})
    for other_id, _other_name in name_rows:
        hits.append({"kind": KIND_NAME, "other_row_id": str(other_id), "bound": True,
                     "alias_origin": ""})
    hit_rows = {str(row[0]) for row in name_rows} | {str(row[0]) for row in alias_rows}
    hits.extend(_alias_hit_records(alias_rows, keys=keys, name_row_ids=name_row_ids))
    for other_id in sorted(links["contradicted"]):
        # A confirmed "these are two people" claim turns the overlap into proof
        # of a real homonym, and it outranks any supporting link on that row.
        if other_id in hit_rows:
            hits.append({"kind": KIND_CONTRADICTION, "other_row_id": other_id,
                         "bound": False, "alias_origin": ""})

    # Catalogue-only probes cannot establish a video's independent identity.
    scoped_proof = (scoped and enabled and _credit_binds_target(exact_credit, keys)
                    and table_exists(conn, LINK_TABLE)
                    and not links["contradicted"])
    unambiguous = scoped_proof and _bound_identity_is_unique(
        hits, truncated=bool(name_truncated or alias_truncated))
    blocking, explained = _attribute_hits(hits, links=links, enabled=enabled,
                                          unambiguous=unambiguous)

    def kinds(rows: list[dict[str, Any]]) -> list[str]:
        return sorted({row["kind"] for row in rows})

    def by_reason(reason: str) -> list[dict[str, Any]]:
        return [row for row in explained if row["explained_by"] == reason]

    linked = by_reason("confirmed_identity_link")
    scoped_hits = by_reason("unbound_alias_sync_overlap")
    return {
        "canonical": keys["canonical"],
        "alias_keys": keys["alias_keys"],
        "err": AMBIGUOUS_ERROR if blocking else None,
        "hits": hits,
        "blocking_kinds": kinds(blocking),
        "explained_kinds": kinds(explained),
        "released_kinds": kinds(linked),
        "scoped_kinds": kinds(scoped_hits),
        "use_links": enabled,
        "use_scope": scoped,
        "aggregate": {
            "blocking": _count_by_kind(blocking),
            "explained": _count_by_kind(explained),
            "rows_examined": len(name_rows) + len(alias_rows),
            "truncated": bool(name_truncated or alias_truncated),
            "links_consulted": len(links["linked"]) + len(links["contradicted"]),
            "released_by": {"confirmed_identity_link": len(linked),
                            "unbound_alias_sync_overlap": len(scoped_hits)},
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
    use_scope: bool | None = None,
) -> tuple[str | None, set[str], str | None]:
    """The gate's own triple: ``(canonical, alias_keys, error)``."""
    report = evaluate_identity_conflicts(conn, performer_id, use_links=use_links,
                                        use_scope=use_scope)
    return report["canonical"], report["alias_keys"], report["err"]
