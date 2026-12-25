"""Read-only loaders feeding :mod:`common.identity_links` from the hub database.

Every statement here is a plain SELECT.  The dry-run CLI owns the transaction
and opens it ``READ ONLY`` with a statement timeout; nothing in this module may
write, lock for update, or call a service.

Evidence channels and their honest availability in the persisted schema today:

* ``operator_decision`` / ``operator_reversal`` -- the executed merge journal
  (``performer_merge_journal``) plus the alias->canonical map; the only channel
  that can confirm links from current data, and only when each side resolves to
  exactly one active row of each provider;
* ``face_lookalike_group`` -- stored lookalike audit groups; supporting only;
* ``profile_backlink_name_joined`` -- legacy ``performer_bios`` provider URLs;
  supporting only because the join to the peer row runs through a name;
* ``scene_co_credit`` / ``profile_backlink_id`` / ``shared_provider_person_ref``
  -- id-level assertions that no other table used to carry. The alias-fix work
  added ``performer_identity_links`` (migration 0057) for exactly that: rows
  acquired from persisted provider payloads stay ``proposed`` until an operator
  confirms them, and only ``confirmed`` rows are loaded as evidence here. The
  loaders still emit none for a pair nobody has confirmed - a name match is not
  evidence and is never loaded as one.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from common.cast_merge import flatten_name
from common.identity_links import PROVIDERS, EvidenceRecord

_SELECT_SHAPE = re.compile(r"^\s*(?:/\*[^*]*\*+(?:[^/*][^*]*\*+)*/\s*)*(select|with)\b",
                           re.IGNORECASE | re.DOTALL)
# The synchronizers write stashdb.org URLs; an earlier revision of this pattern
# only ever matched stashdb.com, so the bio channel silently produced nothing on
# real data. Both spellings stay name-joined and supporting only.
_STASHDB_URL_RE = re.compile(r"stashdb\.(?:org|com)/performers?/([0-9a-fA-F-]{16,40})")


def fetch_all(conn: Any, sql: str, params: tuple = ()) -> list:
    """Execute a guarded SELECT and return its rows."""
    if not _SELECT_SHAPE.match(sql):
        raise ValueError("identity link loaders are read-only; refusing non-SELECT statement")
    return list(conn.execute(sql, params).fetchall())


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()
    return bool(row and row[0] is not None)


def load_catalog_rows(conn: Any) -> list[dict]:
    """All active catalog rows; :func:`identity_links.index_rows` scopes per use.

    The gate port must see every active row (including other providers) to
    reproduce conflicts faithfully, while the duplicate analysis itself filters
    to the two providers under audit.
    """
    rows = fetch_all(conn, """
        SELECT id, source, source_id, name, active
        FROM performer_catalog
        WHERE active = TRUE
    """)
    return [{"id": str(r[0]), "source": str(r[1]), "source_id": str(r[2] or ""),
             "name": str(r[3] or ""), "active": bool(r[4])} for r in rows]


def load_alias_rows(conn: Any) -> list[dict]:
    rows = fetch_all(conn, """
        SELECT performer_id, alias, normalized
        FROM performer_catalog_aliases
        WHERE approved = TRUE
    """)
    return [{"performer_id": str(r[0]), "alias": str(r[1] or ""),
             "normalized": str(r[2] or "")} for r in rows]


def load_journal_pairs(conn: Any) -> list[dict]:
    if not _table_exists(conn, "performer_merge_journal"):
        return []
    rows = fetch_all(conn, """
        SELECT alias, canonical, undone_at, payload FROM performer_merge_journal
    """)
    return [{"alias": str(r[0] or ""), "canonical": str(r[1] or ""), "undone": r[2] is not None,
             "payload": r[3]} for r in rows]


def load_bios(conn: Any) -> list[dict]:
    if not _table_exists(conn, "performer_bios"):
        return []
    rows = fetch_all(conn, """
        SELECT name, stashdb_url, pbc_url FROM performer_bios
    """)
    return [{"name": str(r[0] or ""), "stashdb_url": str(r[1] or ""),
             "pbc_url": str(r[2] or "")} for r in rows]


def load_lookalike_groups(conn: Any) -> dict[str, list[str]]:
    if not _table_exists(conn, "performer_lookalike_exclusions"):
        return {}
    groups: dict[str, list[str]] = defaultdict(list)
    for performer_id, group_label in fetch_all(conn, """
        SELECT performer_id, group_label FROM performer_lookalike_exclusions
    """):
        groups[str(group_label)].append(str(performer_id))
    return dict(groups)


def _rows_by_name_key(rows: list[dict]) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        key = flatten_name(row["name"])
        if key:
            index[key].append(row)
    return dict(index)


def _unique_side(index: dict[str, list[dict]], name: str, provider: str | None = None,
                 ) -> list[dict]:
    """Rows a name resolves to; caller treats len != 1 as an ambiguous binding."""
    match = [row for row in index.get(flatten_name(name), ())
             if provider is None or row["source"] == provider]
    return match


def _journal_pairs(by_name: dict[str, list[dict]], alias: str, canonical: str) -> list[tuple]:
    """Rows a merge entry binds, judged per direction and attributed per pair.

    The journal records spellings, not catalogue ids, so a pair is id-level evidence
    only when the direction it was read through picks exactly one row of each
    provider. Judging uniqueness across both providers - the old lookup - is what
    made the duplicate shape (one row per provider, which is how a synchronized
    catalogue looks) unresolvable: the operator's own merge decision was then
    discarded as a homonym for exactly the pairs it was about.

    The opposite error is just as unsafe, and is what this replaced: one flag for the
    whole entry let the unambiguous direction confirm the pairs the *other* direction
    produced as a homonym. Each pair therefore carries its own verdict, and a pair an
    ambiguous reading touches at all stays ambiguous, even when the other reading of
    the same two spellings happened to be unique.
    """
    confirmed: list[tuple[str, str]] = []
    ambiguous: list[tuple[str, str]] = []
    rows: dict[tuple[str, str], tuple[dict, dict]] = {}
    for left_provider, right_provider in (("stashdb", "fansdb"), ("fansdb", "stashdb")):
        lefts = _unique_side(by_name, alias, left_provider)
        rights = _unique_side(by_name, canonical, right_provider)
        if not lefts or not rights:
            continue
        reached = confirmed if len(lefts) == 1 and len(rights) == 1 else ambiguous
        for left in lefts:
            for right in rights:
                if left["id"] == right["id"] or left["source"] == right["source"]:
                    continue
                key = tuple(sorted((left["id"], right["id"])))
                rows.setdefault(key, (left, right))
                if key not in reached:
                    reached.append(key)
    demoted = set(ambiguous)
    confirmed = [key for key in confirmed if key not in demoted]
    return [(*rows[key], True) for key in confirmed] + [(*rows[key], False) for key in ambiguous]


def evidence_from_journal(journal: list[dict], rows: list[dict]) -> tuple[list[EvidenceRecord], dict]:
    """Merge decisions bound to exactly one active row per provider.

    Attribution is per pair: a spelling that resolves to several rows of one provider
    never confirms the pair it produced, and never confirms a reversal either - such a
    pair is vetoed as a homonym instead. A merge recorded with the two catalogue row
    ids in its payload is bound by those ids, without consulting any spelling.
    """
    from common.performer_identity_links import journal_id_pair

    scoped = [row for row in rows if row["source"] in PROVIDERS]
    by_name = _rows_by_name_key(scoped)
    rows_by_id = {row["id"]: row for row in scoped}
    records: list[EvidenceRecord] = []
    stats = {"journal_pairs": 0, "confirmed": 0, "reversed": 0, "ambiguous_bindings": 0,
             "noop_or_unbound": 0, "id_bound": 0}
    seen: set[tuple[str, str, str]] = set()
    for entry in journal:
        alias, canonical = entry["alias"], entry["canonical"]
        if not alias or not canonical:
            continue
        stats["journal_pairs"] += 1
        left, right = journal_id_pair(entry.get("payload"), rows_by_id)
        if left and right:
            pairs = [(rows_by_id[left], rows_by_id[right], True)]
            stats["id_bound"] += 1
        elif flatten_name(alias) == flatten_name(canonical):
            stats["noop_or_unbound"] += 1
            continue
        else:
            pairs = _journal_pairs(by_name, alias, canonical)
            if not pairs:
                stats["noop_or_unbound"] += 1
                continue
        for left_row, right_row, unique in pairs:
            if unique:
                kind = "operator_reversal" if entry["undone"] else "operator_decision"
                stats["reversed" if entry["undone"] else "confirmed"] += 1
            else:
                kind = "ambiguous_binding"
                stats["ambiguous_bindings"] += 1
            record_key = (kind, *sorted((left_row["id"], right_row["id"])))
            if record_key in seen:
                continue
            seen.add(record_key)
            records.append(EvidenceRecord(kind=kind, left_id=left_row["id"],
                                          right_id=right_row["id"]))
    return records, stats


def evidence_from_lookalikes(groups: dict[str, list[str]],
                             rows_by_id: dict[str, dict]) -> list[EvidenceRecord]:
    """Same lookalike group, different providers: supporting evidence only."""
    records: list[EvidenceRecord] = []
    for members in groups.values():
        active = [rows_by_id[m] for m in members
                  if m in rows_by_id and rows_by_id[m]["source"] in PROVIDERS]
        for left in active:
            for right in active:
                if left["id"] < right["id"] and left["source"] != right["source"]:
                    records.append(EvidenceRecord(kind="face_lookalike_group",
                                                  left_id=left["id"], right_id=right["id"]))
    return records


def _extract_source_id(url: str, pattern: re.Pattern) -> str:
    match = pattern.search(url or "")
    return match.group(1) if match else ""


def evidence_from_bios(bios: list[dict], rows: list[dict]) -> list[EvidenceRecord]:
    """Legacy bio URLs bind a *name* to one provider's id; supporting only.

    The peer row is reached through the bio name, so the join is name-mediated
    and cannot confirm a duplicate on its own.  ``pbc_url`` points at a third
    provider and stays out of scope here.
    """
    scoped = [row for row in rows if row["source"] in PROVIDERS]
    by_name = _rows_by_name_key(scoped)
    by_source_id = {(row["source"], row["source_id"]): row for row in scoped if row["source_id"]}
    records: list[EvidenceRecord] = []
    seen: set[tuple[str, str]] = set()
    for bio in bios:
        stash_id = _extract_source_id(bio["stashdb_url"], _STASHDB_URL_RE)
        hit = by_source_id.get(("stashdb", stash_id)) if stash_id else None
        if hit is None:
            continue
        for other in _unique_side(by_name, bio["name"]):
            if other["source"] == hit["source"]:
                continue
            key = tuple(sorted((hit["id"], other["id"])))
            if key in seen:
                continue
            seen.add(key)
            records.append(EvidenceRecord(kind="profile_backlink_name_joined",
                                          left_id=hit["id"], right_id=other["id"]))
    return records


def evidence_from_identity_links(rows_by_id: dict[str, dict],
                                 links: list[dict]) -> tuple[list[EvidenceRecord], dict]:
    """Operator-confirmed rows of ``performer_identity_links`` as evidence records.

    Only ``supports`` claims become evidence: a confirmed ``contradicts`` claim is
    counter-evidence the conflict gate reads directly, and folding it into the
    positive vocabulary here would invent a kind the policy does not know.
    """
    records: list[EvidenceRecord] = []
    stats = {"confirmed": 0, "contradictions": 0, "inactive_row": 0}
    for link in links:
        left, right = str(link["left_id"]), str(link["right_id"])
        if link.get("polarity") == "contradicts":
            stats["contradictions"] += 1
            continue
        stats["confirmed"] += 1
        if left not in rows_by_id or right not in rows_by_id:
            stats["inactive_row"] += 1
            continue
        records.append(EvidenceRecord(kind=str(link["evidence_kind"]),
                                      left_id=left, right_id=right))
    return records, stats


def load_identity_snapshot(conn: Any) -> dict:
    """One read-only bundle: rows, aliases, evidence records and merge map."""
    rows = load_catalog_rows(conn)
    aliases = load_alias_rows(conn)
    from common.performer_alias_names import alias_map
    from common.performer_identity_links import (
        STATUS_CONFIRMED,
        iter_live_links,
        link_counters,
    )
    journal = load_journal_pairs(conn)
    bios = load_bios(conn)
    groups = load_lookalike_groups(conn)
    rows_by_id = {row["id"]: row for row in rows}
    evidence, journal_stats = evidence_from_journal(journal, rows)
    evidence.extend(evidence_from_lookalikes(groups, rows_by_id))
    evidence.extend(evidence_from_bios(bios, rows))
    durable, durable_stats = evidence_from_identity_links(
        rows_by_id, iter_live_links(conn, statuses=(STATUS_CONFIRMED,)))
    evidence.extend(durable)
    return {"rows": rows, "alias_rows": aliases, "alias_map": alias_map(conn),
            "evidence": evidence, "journal_stats": journal_stats,
            "durable_links": durable_stats, "link_counters": link_counters(conn)}
