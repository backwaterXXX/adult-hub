"""Id-level cross-provider identity claims: acquisition, verification, storage.

The alias gate refuses a performer whenever another active catalogue row shares
a name or an alias. For a person who exists once per provider that refusal is
wrong, but the gate cannot say so while the proof lives only in a report. This
module turns the proof into data: a claim between two *catalogue row ids*, with
the payload that asserted it, so a reviewer can re-check it and the gate can
read it.

Rules that keep this from becoming a second way to guess:

* both sides must be catalogue row ids of two different providers. A name, an
  alias, a lookalike group or a face never produces a claim here - those are
  candidates for a human, and :mod:`common.identity_links` keeps them as
  abstentions;
* every claim carries ``origin_table``, ``origin_key`` and a digest of the
  asserting payload, so it can be traced back to the row that produced it;
* acquisition only ever writes ``proposed`` rows. Positive proof requires an
  actor and an explicit ``confirm`` call. Proposed contradictions also block, so
  nothing becomes proof without a person deciding;
* counter-evidence is stored too (``polarity='contradicts'``): a scene that
  credits both rows as two people blocks harder than silence does;
* an operator's retraction is durable: the retired claim is never re-proposed from
  the same payload, a later claim for the same reading cannot be confirmed, and
  withdrawing one reading leaves the other one in place;
* every decision-changing call - ``record``, a replay of the acquired claims,
  ``confirm``, ``retract`` and the explicit reversal of a wrong retraction - takes
  the same table lock *before* it reads the decision history, because the rows a
  decision is about may not exist yet and a row lock would be nothing to hold. Two
  review paths therefore never both act on the state that existed before the other
  committed; a preview (``dry_run``) reads committed state and locks nothing;
* a retraction is reversible, but only by an explicit, named, reasoned call, and
  only back to ``proposed``. Nothing is re-confirmed automatically: a withdrawn
  decision that was reversed still needs a fresh human confirmation to become
  proof again, and the row keeps both decisions in its history.
* the withdrawal of a reading is consumed one named reversal at a time, and the ledger
  of what has been consumed is the history of each withdrawal itself, so a reading that
  was withdrawn several times has a path back to ``confirmed`` without anyone editing
  the table (see :func:`reinstate_link`).

A decision row is never rewritten in place: :func:`retract_link` and
:func:`reinstate_link` append an event naming the actor, the reason and the instant
to the row's ``note`` chain, so the history of a pair says what was decided, by whom,
when and why - and never only the last of those. The chain is never shortened either:
events are dropped neither by overwriting them nor by folding the oldest into a count,
and a decision whose history the row could not hold whole is refused in its entirety
(:class:`IdentityHistoryError`), so a pair can never be read as having been decided
fewer times than it was. A chain written by the build that did fold keeps its marker,
which says how much of its own past is gone and stays gone.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from typing import Any

from common.cast_merge import cast_names, flatten_name
from common.performer_alias_names import canonical_names
from common.performer_catalog import normalize_name

LINK_TABLE = "performer_identity_links"
REFERENCE_TABLE = "performer_reference_images"
JOURNAL_TABLE = "performer_merge_journal"
SCENE_TABLE = "videos"

STATUS_PROPOSED = "proposed"
STATUS_CONFIRMED = "confirmed"
STATUS_RETRACTED = "retracted"
STATUSES = frozenset({STATUS_PROPOSED, STATUS_CONFIRMED, STATUS_RETRACTED})

POLARITY_SUPPORTS = "supports"
POLARITY_CONTRADICTS = "contradicts"
POLARITIES = frozenset({POLARITY_SUPPORTS, POLARITY_CONTRADICTS})

# One lock, one strength, for every path that changes what a pair proves. SHARE ROW
# EXCLUSIVE blocks the ROW EXCLUSIVE of an INSERT/UPDATE, is self-exclusive, and
# still lets a plain reader through - so a replay, a confirmation and a retraction
# are serialized against each other without serializing the gate's reads.
REVIEW_LOCK_MODE = "SHARE ROW EXCLUSIVE MODE"
RETRACTION_MARK = "retracted by"
REINSTATEMENT_MARK = "reinstated by"
REVERSAL_MARK = "retraction reversed by"
NOTE_JOIN = " | "
# One row's history is an event chain, not a field that the last decision overwrites, and the
# chain is a record only while it is complete: ``note`` is ``text`` (migration 0057), so every
# actor, reason and instant a pair ever accumulated stays readable however long it grows. The
# bound that used to fold the oldest events into a count destroyed the one thing the chain
# exists for - who decided, when and why - so the only limit this module accepts on a chain is
# the column's own, discovered from the database rather than assumed, and a chain it cannot
# hold whole refuses the decision instead of shortening the history.
# The limits that stay bound one input, never the record: one actor's name and one reason.
ACTOR_LIMIT = 64
REASON_LIMIT = 240
# The longest value PostgreSQL stores in one column, which is what an unbounded ``text`` gets.
PG_OCTET_LIMIT = 1073741823
# Every event is stamped with the instant the database recorded it, so the chain on the
# row carries its own chronology instead of relying on the order it happens to be read in.
NOTE_EVENT_FORMAT = 'YYYY-MM-DD"T"HH24:MI:SSOF'
NOTE_EVENT_SQL = ("%s || ' at ' || to_char(CURRENT_TIMESTAMP, "
                  f"'{NOTE_EVENT_FORMAT}')")
# What the database appends to the chain it is handed: the separator, then the instant. Stated
# wider than the 26 characters the format renders ("2026-01-01T00:00:00+00"), because a bound a
# write is checked against has to over-state the value it reserves room for, never under-state it.
NOTE_STAMP_CHARS = 28
# The declared shape of the history column and the CHECK constraints of its table, read from
# the catalog of the database that has to store the chain. ``to_regclass`` rather than a
# regression-prone name lookup, so a schema without the table answers nothing instead of
# raising before the decision that needs the table has said why it is missing.
NOTE_CAPACITY_SQL = """
    SELECT format_type(a.atttypid, a.atttypmod),
           coalesce(string_agg(pg_get_constraintdef(c.oid), ' AND '), '')
    FROM pg_attribute a
    LEFT JOIN pg_constraint c ON c.conrelid = a.attrelid AND c.contype = 'c'
    WHERE a.attrelid = to_regclass(%s) AND a.attname = %s AND NOT a.attisdropped
    GROUP BY a.atttypid, a.atttypmod
"""

# The kinds a confirmed row may carry; every one asserts two provider-native ids.
LINK_KINDS = frozenset({
    "scene_co_credit",             # one scene's credit list bound both rows
    "profile_backlink_id",         # a stored provider URL names the peer's own id
    "operator_decision",           # a merge recorded with catalogue row ids
    "shared_provider_person_ref",  # one external provider person id, two rows
})
CROSS_SOURCES = frozenset({"stashdb", "fansdb"})
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# A chain written by the build that folded events still carries its marker, and the marker is
# the honest statement of what that chain is missing. Nothing in this module writes a new one.
_FOLDED_RE = re.compile(r"^\[(\d+) older events? folded\]$")
# What the catalog says a column may hold: a declared length is in characters, and a CHECK on
# ``length``/``char_length`` is in characters while ``octet_length`` is in bytes.
_DECLARED_LENGTH_RE = re.compile(
    r"^(?:character varying|varchar|character|bpchar|char|nvarchar)\((\d+)\)$", re.IGNORECASE)
_NOTE_LENGTH_RE = re.compile(
    r"\b(octet_length|char_length|character_length|length)\s*\(\s*\(?\s*"
    r"(?:\w+\.)?\"?note\"?\s*\)?\s*\)\s*(<=|<)\s*(\d+)", re.IGNORECASE)
# The event :func:`reinstate_link` appends, with the instant the database stamped on it.
_REVERSAL_EVENT_RE = re.compile(
    rf"^{REVERSAL_MARK} .+ at \d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}"
    r"(Z|[+-]\d{2}(?::?\d{2})?)$")
_PROVIDER_REF_RE = re.compile(r"^(stashdb|fansdb|theporndb|tpdb):(.+)$")
_MAX_ASSERTIONS = 20000


class IdentityHistoryError(ValueError):
    """A decision whose full history this row cannot carry, so none of it is written.

    Refusing is a :class:`ValueError` because that is what the review paths already treat a
    rejected pair as: the caller rolls its transaction back, the row keeps the state and the
    history it had, and the operator reads why instead of reading a chain that lost events.
    """


def table_exists(conn: Any, table: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()
    return bool(row and row[0] is not None)


def pair_key(left_id: str, right_id: str) -> tuple[str, str]:
    left, right = str(left_id), str(right_id)
    return (left, right) if left <= right else (right, left)


def provider_pair(left_id: str, right_id: str) -> str:
    """Sorted provider labels of a row pair, e.g. ``fansdb|stashdb``."""
    return "|".join(sorted({provider_of(left_id), provider_of(right_id)}))


def provider_of(row_id: str) -> str:
    return str(row_id or "").split(":", 1)[0] if ":" in str(row_id or "") else ""


def assertion_sha256(parts: Any) -> str:
    """Digest of the asserting payload, so a claim can be tied back to its data."""
    blob = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _rows(conn: Any, sql: str, params: tuple = ()) -> list:
    """SELECT-only guard: this module must never be the thing that writes catalog."""
    if not re.match(r"^\s*(select|with)\b", sql, re.IGNORECASE):
        raise ValueError("identity link acquisition is read-only; refusing non-SELECT statement")
    return list(conn.execute(sql, params).fetchall())


def _index(rows_by_id: dict[str, dict]) -> dict[str, dict]:
    return {str(row["id"]): row for row in rows_by_id.values()}


def load_active_rows(conn: Any) -> dict[str, dict]:
    """Active catalogue rows of the providers under audit, by id."""
    rows = _rows(conn, """
        SELECT id, source, source_id, name
        FROM performer_catalog
        WHERE active = TRUE AND source = ANY(%s)
    """, (sorted(CROSS_SOURCES),))
    return {str(r[0]): {"id": str(r[0]), "source": str(r[1]), "source_id": str(r[2] or ""),
                        "name": str(r[3] or "")} for r in rows}


def load_alias_rows(conn: Any) -> dict[str, list[dict]]:
    """Approved alias rows per catalogue row (text + stored normalized key)."""
    by_row: dict[str, list[dict]] = defaultdict(list)
    for performer_id, alias, normalized in _rows(conn, """
        SELECT performer_id, alias, normalized
        FROM performer_catalog_aliases
        WHERE approved = TRUE
    """):
        by_row[str(performer_id)].append({"alias": str(alias or ""),
                                          "normalized": str(normalized or "")})
    return dict(by_row)


# ---------------------------------------------------------------------------
# Acquisition: persisted payloads that name provider-native ids on both sides
# ---------------------------------------------------------------------------


def shared_provider_person_refs(conn: Any, rows_by_id: dict[str, dict],
                                ) -> tuple[list[dict], dict[str, int]]:
    """Two catalogue rows credited as the same person by a third provider.

    ``performer_reference_images`` stores, per catalogue row, the *native* person
    id of the provider the references came from. When a StashDB row and a FansDB
    row both carry the same external person id, the assertion is about ids on
    both sides and does not read a name; when only one row carries it, the peer
    is not asserted and no claim exists.
    """
    stats = {"reference_rows": 0, "groups": 0, "single_sided": 0, "many_to_one": 0,
             "same_provider": 0, "claims": 0}
    grouped: dict[tuple[str, str], set[str]] = defaultdict(set)
    for source, source_person_id, performer_id in _rows(conn, f"""
        SELECT r.source, r.source_person_id, r.performer_id
        FROM {REFERENCE_TABLE} r
        JOIN performer_catalog c ON c.id = r.performer_id
        WHERE r.active = TRUE AND c.active = TRUE
    """):
        stats["reference_rows"] += 1
        row_id = str(performer_id)
        if (row_id not in rows_by_id or not str(source or "").strip()
                or not str(source_person_id or "").strip()
                or str(source_person_id).strip().lower() in {"none", "null", "unknown", "0"}):
            continue
        grouped[(str(source), str(source_person_id))].add(row_id)
    claims: list[dict] = []
    for (source, person_id), members in sorted(grouped.items()):
        if len(members) < 2:
            stats["single_sided"] += 1
            continue
        stats["groups"] += 1
        if len(members) > 2:
            # One person id credited on more than two rows does not say which two
            # are the same identity: nothing is claimed, and the aggregate says why.
            stats["many_to_one"] += 1
            continue
        ordered = sorted(members)
        providers = {rows_by_id[m]["source"] for m in ordered if m in rows_by_id}
        if len(providers) < 2:
            stats["same_provider"] += 1
            continue
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                if rows_by_id[left]["source"] == rows_by_id[right]["source"]:
                    continue
                claims.append({
                    "left_id": left, "right_id": right,
                    "evidence_kind": "shared_provider_person_ref",
                    "polarity": POLARITY_SUPPORTS,
                    "origin_table": REFERENCE_TABLE,
                    "origin_key": f"{source}:{person_id}"[:255],
                    "assertion_sha256": assertion_sha256(
                        {"source": source, "person": person_id, "rows": ordered}),
                })
                stats["claims"] += 1
    return claims, stats


def _resolution_payload(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            value = json.loads(raw or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def scene_credit_claims(conn: Any, rows_by_id: dict[str, dict], *, limit: int = 4000,
                        ) -> tuple[list[dict], dict[str, int]]:
    """Claims read out of scene resolutions that list ids of two providers.

    A shared name cannot prove identity. Retain only negative evidence from
    distinct credits. Positive evidence requires independent, provider-bound ids.
    """
    stats = {"resolutions": 0, "cross_provider_ids": 0, "links": 0, "contradictions": 0,
             "undecidable": 0}
    claims: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    alias_rows = load_alias_rows(conn)
    for video_id, source, external_id, raw in _rows(conn, f"""
        SELECT id, scene_match_source, scene_match_external_id, performer_resolution
        FROM {SCENE_TABLE}
        WHERE performer_resolution IS NOT NULL AND scene_match_external_id IS NOT NULL
        ORDER BY scene_matched_at DESC NULLS LAST LIMIT %s
    """, (max(1, min(int(limit), 50000)),)):
        stats["resolutions"] += 1
        resolution = _resolution_payload(raw)
        ids = resolution.get("performer_ids")
        if (not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)
                or not str(source or "").strip() or not str(external_id or "").strip()):
            continue
        providers = {provider_of(row_id) for row_id in ids} & set(CROSS_SOURCES)
        if len(providers) < 2 or len(set(ids)) < 2:
            continue
        stats["cross_provider_ids"] += 1
        credits = [flatten_name(name) for name in canonical_names(
            cast_names(resolution.get("scene_performers")
                       or resolution.get("performer_names") or []), {})]
        claims.extend(_scene_claims_for(
            video_id=str(video_id), scene_source=str(source or ""),
            scene_id=str(external_id or ""), ids=ids, credits=credits,
            rows_by_id=rows_by_id, alias_rows=alias_rows, stats=stats, seen=seen))
    return claims, stats


def _row_text_keys(row_id: str, rows_by_id: dict[str, dict],
                   alias_rows: dict[str, list[dict]]) -> set[str]:
    row = rows_by_id.get(row_id)
    if row is None:
        return set()
    keys = {flatten_name(row["name"]), normalize_name(row["name"])}
    for alias in alias_rows.get(row_id, ()):
        keys.add(flatten_name(alias["alias"]))
        keys.add(str(alias["normalized"] or "") or normalize_name(alias["alias"]))
    return {key for key in keys if key}


def _scene_claims_for(*, video_id: str, scene_source: str, scene_id: str, ids: list[str],
                      credits: list[str], rows_by_id: dict[str, dict],
                      alias_rows: dict[str, list[dict]], stats: dict[str, int],
                      seen: set[tuple[str, str, str]]) -> list[dict]:
    ordered = sorted(set(ids))
    origin = f"{video_id}|{scene_source}:{scene_id}"[:255]
    claims: list[dict] = []
    for index, left in enumerate(ordered):
        for right in ordered[index + 1:]:
            if left not in rows_by_id or right not in rows_by_id:
                continue
            if {provider_of(left), provider_of(right)} != CROSS_SOURCES:
                continue
            left_keys = _row_text_keys(left, rows_by_id, alias_rows)
            right_keys = _row_text_keys(right, rows_by_id, alias_rows)
            shared = left_keys & right_keys & set(credits)
            distinct = bool(credits) and not shared and bool(left_keys & set(credits)) \
                and bool(right_keys & set(credits))
            if distinct and len(credits) >= 2:
                polarity, kind, bucket = POLARITY_CONTRADICTS, "scene_co_credit", "contradictions"
            else:
                stats["undecidable"] += 1
                continue
            key = (left, right, polarity)
            if key in seen:
                continue
            seen.add(key)
            stats[bucket] += 1
            claims.append({
                "left_id": left, "right_id": right, "evidence_kind": kind,
                "polarity": polarity, "origin_table": SCENE_TABLE, "origin_key": origin,
                "assertion_sha256": assertion_sha256(
                    {"video": video_id, "scene": f"{scene_source}:{scene_id}",
                     "left": left, "right": right, "credits": sorted(credits)}),
            })
    return claims


def journal_id_claims(conn: Any, rows_by_id: dict[str, dict]) -> tuple[list[dict], dict[str, int]]:
    """Merges that recorded catalogue row ids, at id level on both sides.

    The journal keys its rows by names; only a payload that also carries the two
    row ids proves an operator decision about *these* rows. A name-only journal
    row contributes nothing here: :mod:`common.identity_links` may use it as a
    bound decision, but it is never promoted to an id-level link.
    """
    stats = {"journal_rows": 0, "id_bound": 0, "name_only": 0, "already_undone": 0}
    claims: list[dict] = []
    if not table_exists(conn, JOURNAL_TABLE):
        return claims, stats
    for merge_id, payload_raw, undone_at in _rows(conn, f"""
        SELECT merge_id, payload, undone_at FROM {JOURNAL_TABLE}
        ORDER BY created_at DESC LIMIT 5000
    """):
        stats["journal_rows"] += 1
        left, right = journal_id_pair(payload_raw, rows_by_id)
        if not left or not right:
            stats["name_only"] += 1
            continue
        if undone_at is not None:
            stats["already_undone"] += 1
            polarity, kind = POLARITY_CONTRADICTS, "operator_decision"
        else:
            polarity, kind = POLARITY_SUPPORTS, "operator_decision"
        stats["id_bound"] += 1
        claims.append({
            "left_id": left, "right_id": right, "evidence_kind": kind, "polarity": polarity,
            "origin_table": JOURNAL_TABLE, "origin_key": str(merge_id)[:255],
            "assertion_sha256": assertion_sha256({"merge_id": str(merge_id),
                                                  "left": left, "right": right,
                                                  "undone": undone_at is not None}),
        })
    return claims, stats


def journal_id_pair(payload: Any, rows_by_id: dict[str, dict]) -> tuple[str, str]:
    """The two catalogue rows a recorded merge names, if it names any.

    One definition, shared by the durable-link acquisition and the evidence loader,
    so a merge that was recorded *with* row ids is bound by those ids on both sides
    rather than re-resolved from a spelling. A payload without them is not an
    id-level assertion: the caller falls back to name binding and inherits its
    ambiguity rules.
    """
    entries = _resolution_payload(payload).get("pairs")
    if not isinstance(entries, list):
        return "", ""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        left = str(entry.get("alias_id") or entry.get("from_id") or "").strip()
        right = str(entry.get("canonical_id") or entry.get("to_id") or "").strip()
        if left in rows_by_id and right in rows_by_id and left != right \
                and provider_of(left) != provider_of(right):
            return pair_key(left, right)
    return "", ""


def collect_link_assertions(conn: Any, *, limit: int = 4000) -> list[dict]:
    """Every id-level claim the persisted payloads support, as ``proposed`` rows.

    Pure read. The result is deliberately ordered and de-duplicated so two runs
    over the same data produce the same list, and each entry names the payload it
    came from so a reviewer can check it without trusting this module.
    """
    rows_by_id = _index(load_active_rows(conn))
    claims: list[dict] = []
    claim_stats: dict[str, dict[str, int]] = {}
    for name, producer in (("shared_provider_person_ref", shared_provider_person_refs),
                           ("scene_co_credit", scene_credit_claims),
                           ("journal", journal_id_claims)):
        produced, stats = producer(conn, rows_by_id, limit=limit) \
            if name == "scene_co_credit" else producer(conn, rows_by_id)
        claims.extend(produced)
        claim_stats[name] = stats
    ordered = sorted(claims, key=lambda item: (item["polarity"], item["evidence_kind"],
                                               item["left_id"], item["right_id"]))
    deduped: dict[tuple[str, str, str, str], dict] = {}
    for item in ordered:
        key = (item["left_id"], item["right_id"], item["evidence_kind"], item["polarity"])
        deduped.setdefault(key, item)
    result = []
    for item in deduped.values():
        left, right = pair_key(item["left_id"], item["right_id"])
        result.append({**item, "left_id": left, "right_id": right,
                       "provider_pair": provider_pair(left, right),
                       "status": STATUS_PROPOSED})
    return result[:_MAX_ASSERTIONS]


def assertion_stats(conn: Any, *, limit: int = 4000) -> dict:
    """Aggregate-only view of what acquisition found (no ids, no names)."""
    rows_by_id = _index(load_active_rows(conn))
    alias_rows = load_alias_rows(conn)
    refs, ref_stats = shared_provider_person_refs(conn, rows_by_id)
    scenes, scene_stats = scene_credit_claims(conn, rows_by_id, limit=limit)
    journal, journal_stats = journal_id_claims(conn, rows_by_id)
    by_kind: dict[str, int] = defaultdict(int)
    by_polarity: dict[str, int] = defaultdict(int)
    for item in refs + scenes + journal:
        by_kind[item["evidence_kind"]] += 1
        by_polarity[item["polarity"]] += 1
    return {"cross_provider_rows": len(rows_by_id),
            "alias_rows": sum(len(value) for value in alias_rows.values()),
            "candidates": {"by_kind": dict(sorted(by_kind.items())),
                           "by_polarity": dict(sorted(by_polarity.items())),
                           "total": len(refs) + len(scenes) + len(journal)},
            "channels": {"shared_provider_person_ref": ref_stats,
                         "scene_co_credit": scene_stats,
                         "journal": journal_stats}}


# ---------------------------------------------------------------------------
# Reading links for the gate
# ---------------------------------------------------------------------------


def _live_link_rows(conn: Any, performer_id: str, *, statuses: tuple[str, ...]) -> list[tuple]:
    if not table_exists(conn, LINK_TABLE):
        return []
    return _rows(conn, f"""
        SELECT left_performer_id, right_performer_id, polarity, status, evidence_kind
        FROM {LINK_TABLE}
        WHERE (left_performer_id = %s OR right_performer_id = %s)
          AND status = ANY(%s)
    """, (str(performer_id), str(performer_id), list(statuses)))


def load_link_state(conn: Any, performer_id: str) -> dict[str, set[str]]:
    """Confirmed partners, confirmed counter-evidence, and unconfirmed candidates."""
    state = {"linked": set(), "contradicted": set(), "proposed": set()}
    for left, right, polarity, status, _kind in _live_link_rows(
            conn, performer_id, statuses=(STATUS_CONFIRMED, STATUS_PROPOSED)):
        peer = right if str(left) == str(performer_id) else left
        if status == STATUS_PROPOSED:
            state["proposed"].add(str(peer))
        if polarity == POLARITY_CONTRADICTS:
            state["contradicted"].add(str(peer))
        elif (status == STATUS_CONFIRMED and _kind in LINK_KINDS - {"scene_co_credit"}
              and {provider_of(left), provider_of(right)} == CROSS_SOURCES):
            state["linked"].add(str(peer))
    return state


def iter_live_links(conn: Any, *, statuses: tuple[str, ...] = (STATUS_CONFIRMED,)) -> list[dict]:
    """All live claims, for aggregate models that already hold the catalog."""
    if not table_exists(conn, LINK_TABLE):
        return []
    return [{"left_id": str(row[0]), "right_id": str(row[1]), "polarity": str(row[2]),
             "status": str(row[3]), "evidence_kind": str(row[4])}
            for row in _rows(conn, f"""
                SELECT left_performer_id, right_performer_id, polarity, status, evidence_kind
                FROM {LINK_TABLE} WHERE status = ANY(%s) ORDER BY link_id LIMIT 20000
            """, (list(statuses),))]


def link_counters(conn: Any) -> dict[str, int]:
    """How much proof exists, by status and polarity - counts only."""
    if not table_exists(conn, LINK_TABLE):
        return {"table": 0}
    rows = _rows(conn, f"""
        SELECT status, polarity, count(*) FROM {LINK_TABLE}
        GROUP BY status, polarity ORDER BY status, polarity
    """)
    return {"table": 1, **{f"{status}|{polarity}": int(count)
                           for status, polarity, count in rows}}


# ---------------------------------------------------------------------------
# Recording claims (explicit, operator-driven)
# ---------------------------------------------------------------------------


def validate_assertion(assertion: dict) -> tuple[str, str]:
    """Normalize an assertion and refuse anything that is not an id-level claim."""
    left, right = pair_key(assertion.get("left_id", ""), assertion.get("right_id", ""))
    if not left or not right or left == right:
        raise ValueError("a link needs two different catalogue row ids")
    if provider_of(left) not in CROSS_SOURCES or provider_of(right) not in CROSS_SOURCES:
        raise ValueError("a link must join rows of two audited providers, by id")
    if provider_of(left) == provider_of(right):
        raise ValueError("a link must join rows of different providers")
    kind = str(assertion.get("evidence_kind") or "")
    if kind not in LINK_KINDS:
        raise ValueError(f"unknown identity link evidence kind: {kind!r}")
    polarity = str(assertion.get("polarity") or POLARITY_SUPPORTS)
    if polarity not in POLARITIES:
        raise ValueError(f"unknown identity link polarity: {polarity!r}")
    status = str(assertion.get("status") or STATUS_PROPOSED)
    if status not in STATUSES:
        raise ValueError(f"unknown identity link status: {status!r}")
    origin_table = str(assertion.get("origin_table") or "").strip()
    origin_key = str(assertion.get("origin_key") or "").strip()
    if not origin_table or not origin_key:
        raise ValueError("a link must name the payload it was read from")
    digest = str(assertion.get("assertion_sha256") or "")
    if not _SHA_RE.match(digest):
        raise ValueError("a link must carry a sha256 digest of its assertion")
    return left, right


def record_assertions(conn: Any, assertions: list[dict], *, actor: str | None = None,
                      dry_run: bool = True, confirm: bool = False) -> dict:
    """Store acquired claims. ``proposed`` by default; confirmation is explicit.

    A confirmation without a named actor is refused rather than guessed, because
    ``confirmed`` is the one state the gate trusts, and writing it is a human
    decision. The retraction history is read after the review lock, so a replay
    cannot insert a claim that a retraction committing in parallel had just retired.
    Nothing here merges catalogue rows, edits a cast or touches a
    manual change: it only records a claim about two ids and its provenance.
    """
    actor = str(actor or "").strip()
    if confirm:
        raise ValueError("record only proposes evidence; confirm each pair separately")
    _serialize_review(conn, dry_run=dry_run)

    stats = {"seen": len(assertions), "invalid": 0, "written": 0, "already_present": 0,
             "conflict_skipped": 0, "operator_retired": 0, "confirmed": 0, "proposed": 0,
             "serialized": not dry_run}
    existing = {(*pair_key(a, b), polarity) for a, b, polarity, _, _ in _all_live(conn)}
    retired = _all_retired_claims(conn)
    for assertion in assertions:
        try:
            left, right = validate_assertion(assertion)
        except ValueError:
            stats["invalid"] += 1
            continue
        status = STATUS_PROPOSED
        polarity = str(assertion.get("polarity") or POLARITY_SUPPORTS)
        if (assertion.get("status", status) != status
                or (assertion["evidence_kind"] == "scene_co_credit" and polarity == POLARITY_SUPPORTS)):
            stats["invalid"] += 1
            continue
        key = (left, right, polarity)
        if key in existing:
            stats["already_present"] += 1
            continue
        if (left, right, polarity, str(assertion["origin_table"])[:120],
                str(assertion["origin_key"])[:255]) in retired:
            stats["operator_retired"] += 1
            continue
        existing.add(key)
        if dry_run:
            stats[status] += 1
            continue
        row = conn.execute(f"""
            INSERT INTO {LINK_TABLE}
                (left_performer_id, right_performer_id, provider_pair, evidence_kind, polarity,
                 status, origin_table, origin_key, assertion_sha256, actor, note,
                 confirmed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s = 'confirmed' THEN CURRENT_TIMESTAMP ELSE NULL END)
            ON CONFLICT DO NOTHING
            RETURNING link_id
        """, (left, right, provider_pair(left, right), assertion["evidence_kind"], polarity,
              status, str(assertion["origin_table"])[:120], str(assertion["origin_key"])[:255],
              assertion["assertion_sha256"], actor or None,
              str(assertion.get("note") or "")[:400], status)).fetchone()
        if row is None:
            stats["already_present"] += 1
        else:
            stats["written"] += 1
            stats[status] += 1
    stats["writes"] = not dry_run
    return stats


def _all_live(conn: Any) -> list[tuple]:
    if not table_exists(conn, LINK_TABLE):
        return []
    return _rows(conn, f"""
        SELECT left_performer_id, right_performer_id, polarity, status, evidence_kind
        FROM {LINK_TABLE} WHERE status <> 'retracted'
    """)


def _all_retired_claims(conn: Any) -> set[tuple[str, str, str, str, str]]:
    """Every claim an operator retired, keyed by its own provenance.

    A retraction is a decision about *this* assertion, so the record of it must
    outlive the row it withdrew: otherwise the next acquisition pass reads the
    same provider payload again and hands the pair back as if nobody had said no.
    """
    if not table_exists(conn, LINK_TABLE):
        return set()
    return {(*pair_key(left, right), str(polarity), str(origin_table), str(origin_key))
            for left, right, polarity, origin_table, origin_key in _rows(conn, f"""
                SELECT left_performer_id, right_performer_id, polarity,
                       origin_table, origin_key
                FROM {LINK_TABLE} WHERE status = 'retracted'
            """)}


def _pair_match(left: str, right: str) -> tuple[str, tuple[str, ...]]:
    """A pair predicate that holds whichever column a row was stored in.

    The table CHECK orders the ids, and :func:`pair_key` orders the arguments, so a
    normalized match would be enough today. It is not enough for a decision path:
    a call written as (right, left) must serialize against and retire the very same
    rows as a call written the other way round, so no reviewer can address one
    reading of a pair twice by swapping the arguments.
    """
    return ("((left_performer_id = %s AND right_performer_id = %s)"
            " OR (left_performer_id = %s AND right_performer_id = %s))",
            (left, right, right, left))


def _serialize_review(conn: Any, *, dry_run: bool) -> None:
    """Take the review lock before the decision history is read.

    One guard for every write path: a session the database already declared
    read-only refuses here rather than failing on the lock, and a dry run must not
    block the review it is describing, so it reads committed state and can
    legitimately be stale. A lock taken here is held to the caller's commit or
    rollback.
    """
    if dry_run:
        return
    if str(conn.execute("SHOW transaction_read_only").fetchone()[0]) == "on":
        raise ValueError("refusing to write inside a read-only transaction")
    conn.execute(f"LOCK TABLE {LINK_TABLE} IN {REVIEW_LOCK_MODE}")


def _read_pair_history(conn: Any, left: str, right: str) -> list[dict]:
    """Every row of this pair, live and withdrawn, as the decision paths read it.

    The read itself takes no lock: :func:`_pair_history` is the entry point that
    serializes first, and a path that has to see the effect of its own write re-reads
    through this function while it still holds that lock.
    """
    if not table_exists(conn, LINK_TABLE):
        return []
    match, params = _pair_match(left, right)
    return [{"link_id": int(row[0]), "left_id": str(row[1]), "right_id": str(row[2]),
             "polarity": str(row[3]), "status": str(row[4]), "kind": str(row[5]),
             "origin_table": str(row[6]), "origin_key": str(row[7]),
             "note": str(row[8] or ""), "retracted_at": row[9]}
            for row in _rows(conn, f"""
        SELECT link_id, left_performer_id, right_performer_id, polarity, status,
               evidence_kind, origin_table, origin_key, note, retracted_at
        FROM {LINK_TABLE}
        WHERE {match}
        ORDER BY link_id
    """, params)]


def _pair_history(conn: Any, left: str, right: str, *, dry_run: bool) -> list[dict]:
    """Serialize the review, then read the pair's decision history.

    The lock is taken even when the pair has no live row: what is being decided is the
    pair's history, and a read of that history is only trustworthy if the replay that
    could add to it - and the retraction that could retire it - are excluded first.
    """
    _serialize_review(conn, dry_run=dry_run)
    return _read_pair_history(conn, left, right)


def _reading_rows(rows: list[dict], polarity: str) -> tuple[list[dict], list[dict]]:
    """The live claim and the withdrawn claims of one reading of the pair."""
    of_reading = [row for row in rows if row["polarity"] == polarity]
    return ([row for row in of_reading if row["status"] != STATUS_RETRACTED],
            [row for row in of_reading if row["status"] == STATUS_RETRACTED])


def _reversal_recorded(row: dict) -> bool:
    """Whether a named reversal has already consumed this withdrawal.

    The ledger is the withdrawal's own history: a reversal appends a stamped
    ``retraction reversed by <actor>: <reason>`` event to the retired row it consumes, and
    nothing else in this module ever writes to a retired row, so the entry is both the
    audit of who overruled the veto and the record that says the veto no longer blocks.
    Requiring the database's stamp on the last event keeps the test about a write this
    module made rather than about text an acquisition happened to carry.
    """
    events = _events(row["note"])
    return bool(events) and bool(_REVERSAL_EVENT_RE.match(events[-1]))


def _standing_retractions(rows: list[dict], polarity: str) -> list[dict]:
    """Withdrawals of one reading that still block, newest reversal target first.

    One reversal consumes one withdrawal, so a reading retired twice needs two named
    reversals before it can be proof again. The newest withdrawal is the one a caller means
    when they say the veto was wrong, and a pair is never unwound from the oldest decision.
    """
    return sorted((row for row in rows if row["polarity"] == polarity
                   and row["status"] == STATUS_RETRACTED and not _reversal_recorded(row)),
                  key=lambda row: (str(row["retracted_at"] or ""), int(row["link_id"])),
                  reverse=True)


def _events(note: str) -> list[str]:
    """The decisions on a row, oldest first, exactly as they were written."""
    return [item for item in str(note or "").split(NOTE_JOIN) if item.strip()]


def _folded_events(note: str) -> int:
    """How many events a chain that predates this build lost, none for a whole chain.

    Reported rather than repaired: folding overwrote the actor, the reason and the instant of
    the events it dropped, so no reading of the row can name them again. A marker stays in the
    history to say the chain is short of its own past.
    """
    events = _events(note)
    head = _FOLDED_RE.match(events[0]) if events else None
    return int(head.group(1)) if head else 0


def _actor_name(actor: str) -> str:
    return _single_event(str(actor or "").strip()[:ACTOR_LIMIT])


def _reason_text(reason: str) -> str:
    return _single_event(re.sub(r"\s+", " ", str(reason or "")).strip()[:REASON_LIMIT])


def _single_event(text: str) -> str:
    """Text that cannot end the event it is quoted inside.

    ``note`` is read back as a chain of decisions, so a pipe inside an actor or a reason
    would let one quoted string look like two events.
    """
    return text.replace("|", "\u00a6")


def _append_note(note: str, event: str) -> str:
    """The row's history with one more decision on it, and nothing taken off.

    Append-only on purpose: a retraction that overwrote ``note`` destroyed the actor and the
    reason of every decision before it, so a pair withdrawn, restored and withdrawn again read
    as a pair that had been withdrawn once, by the last person to touch it. Folding was the same
    loss with a number on it - past a fixed bound the oldest events left the row and only how
    many had gone stayed - and a chain that cannot say who decided what is not an audit trail.
    So no event is ever dropped, and a chain that arrived carrying a fold marker keeps it: what
    an earlier build lost is recorded as lost rather than quietly presented as the whole story.
    """
    return NOTE_JOIN.join(_events(note) + [str(event)])


def _note_capacity(conn: Any) -> tuple[int, int]:
    """(characters, octets) the ``note`` column of this database will store.

    Read from the catalog because the answer decides whether a long history is writable at all:
    the ``text`` column migration 0057 created reaches the varlena ceiling, a
    ``character varying(n)`` stops at n characters and a length CHECK stops exactly where it
    says. Nothing is assumed about the deployed schema and nothing is migrated to fit this
    module - a narrowing somebody else chose is honored, not worked around. A column this probe
    cannot see (a schema without the table, a connection that does not answer) gets the ceiling,
    and :func:`_require_written_history` is what the decision then has to rely on.
    """
    limits = (PG_OCTET_LIMIT, PG_OCTET_LIMIT)
    row = _rows(conn, NOTE_CAPACITY_SQL, (f"public.{LINK_TABLE}", "note"))
    if not row or row[0][0] is None:
        return limits
    declared, checks = str(row[0][0]), str(row[0][1] or "")
    declared_length = _DECLARED_LENGTH_RE.match(declared.strip())
    # A declared length counts characters, so the octet ceiling stays where PostgreSQL put it:
    # a history written in a non-Latin script reaches its byte bound only at the byte bound.
    max_chars, max_octets = ((int(declared_length.group(1)), PG_OCTET_LIMIT)
                             if declared_length else limits)
    for function, operator, digits in _NOTE_LENGTH_RE.findall(checks):
        bound = int(digits) - (1 if operator == "<" else 0)
        if function.lower() == "octet_length":
            max_octets = min(max_octets, bound)
        else:
            max_chars = min(max_chars, bound)
    return max(0, max_chars), max(0, max_octets)


def _require_storeable_history(conn: Any, chain: str) -> None:
    """Refuse a decision whose history the column cannot hold, before anything is written.

    Checked ahead of the write so a refusal never leaves the caller mid-transaction on an error
    the database raised: the pair keeps its state and its history, and the answer names the
    column that is too small for it. The bound is stated in octets beside characters because the
    value is stored in the database encoding, which a reason full of non-Latin characters can
    reach long before the same reason reaches its character count.
    """
    max_chars, max_octets = _note_capacity(conn)
    # The chain is what this call hands over; the database appends the instant that stamps it, so
    # the room the write needs is the chain plus that suffix (:data:`NOTE_STAMP_CHARS`).
    chars, octets = len(chain) + NOTE_STAMP_CHARS, len(chain.encode("utf-8")) + NOTE_STAMP_CHARS
    if chars <= max_chars and octets <= max_octets:
        return
    raise IdentityHistoryError(
        f"{LINK_TABLE}.note stores at most {max_chars} characters and {max_octets} octets, this "
        f"decision needs {chars} and {octets}: refusing to write a history that would drop older "
        "events (widen the column, or retire this pair and record a fresh claim)")


def _require_written_history(rows: list[dict], link_ids: set[int], chain: str) -> None:
    """Every row the decision wrote must carry the whole chain and its own stamp.

    A column that clips without complaining (a fixed-length type, a trigger that rewrites the
    value) would otherwise leave this module reporting a decision whose history is shorter than
    the one it handed over. Comparing the stored events with the chain, in the same transaction
    and under the same review lock as the write, is the only evidence the row can give that
    nothing was lost; without it the refusal arrives after the damage is committed.
    """
    expected = _events(chain)
    for row in rows:
        if int(row["link_id"]) not in link_ids:
            continue
        written = _events(row["note"])
        if (len(written) == len(expected) and written[:-1] == expected[:-1]
                and written[-1].startswith(expected[-1] + " at ")):
            continue
        raise IdentityHistoryError(
            f"{LINK_TABLE} row {row['link_id']} stored {len(written)} of {len(expected)} "
            "decision events: refusing a decision whose history the row did not keep")


def _history_report(rows: list[dict], link_id: int) -> dict:
    """What the row that carries the decision now says about its own past.

    Reported with the outcome because a reviewer reading ``retracted: 1`` has to be able to tell
    a complete chain from one that predates this build, and the second case must not be able to
    read as the first. The count is what the row holds, not what this call wrote.
    """
    row = next((item for item in rows if int(item["link_id"]) == link_id), None)
    note = str(row["note"]) if row else ""
    return {"history_events": len(_events(note)), "history_incomplete": _folded_events(note)}


def confirm_link(conn: Any, left_id: str, right_id: str, *, actor: str,
                 dry_run: bool = True) -> dict:
    """Promote an acquired candidate to proof - only ever a human decision.

    The candidate must already exist with its provenance, so a confirmation
    cannot invent evidence: the row that becomes ``confirmed`` was produced by
    :func:`collect_link_assertions` from a persisted provider payload or from an
    executed merge. A pair with standing counter-evidence is refused.

    A withdrawal of the same reading that no reversal has consumed is refused too, and
    it stays refused however many newer claims arrive for it: a claim that surfaces
    later from a different payload is new provenance for the same decision, not a reason
    to reverse it. What lifts that block is :func:`reinstate_link` - one named, reasoned
    call per withdrawal - never a retry of this one, and never a row edited by hand.
    """
    if not str(actor or "").strip():
        raise ValueError("confirming an identity link needs an actor")
    left, right = pair_key(left_id, right_id)
    rows = _pair_history(conn, left, right, dry_run=dry_run)
    live = [row for row in rows if row["status"] != STATUS_RETRACTED]
    polarities = {row["polarity"] for row in live}
    result = {"candidates": len(live), "matched": 0, "confirmed": 0,
              "blocked_by_counter_evidence": 0, "blocked_by_operator_retraction": 0,
              "standing_retractions": 0, "polarity": None, "serialized": not dry_run,
              "writes": not dry_run}
    if not live:
        return result
    if {provider_of(left), provider_of(right)} != CROSS_SOURCES:
        raise ValueError("confirmation needs one id from each provider")
    if len(polarities) != 1 or any(
            row["polarity"] == POLARITY_SUPPORTS and row["kind"] == "scene_co_credit"
            for row in live):
        # Both readings of this pair are recorded; promoting either one would
        # silently pick a side of a contradiction.
        result["blocked_by_counter_evidence"] = len(live)
        return result
    polarity = POLARITY_SUPPORTS if POLARITY_SUPPORTS in polarities else POLARITY_CONTRADICTS
    result["polarity"] = polarity
    standing = _standing_retractions(rows, polarity)
    result["standing_retractions"] = len(standing)
    if standing:
        result["blocked_by_operator_retraction"] = len(standing)
        return result
    result["matched"] = sum(row["status"] == STATUS_PROPOSED for row in live)
    if dry_run:
        return result
    match, params = _pair_match(left, right)
    updated = conn.execute(f"""
        UPDATE {LINK_TABLE} SET status = 'confirmed', confirmed_at = CURRENT_TIMESTAMP,
               actor = %s
        WHERE {match} AND polarity = %s AND status = 'proposed'
        RETURNING link_id
    """, (_actor_name(actor), *params, polarity)).fetchall()
    result["confirmed"] = len(updated)
    return result


def retract_link(conn: Any, left_id: str, right_id: str, *, actor: str,
                 reason: str | None = None, polarity: str = POLARITY_SUPPORTS,
                 dry_run: bool = True) -> dict:
    """Withdraw one reading of a pair; the other reading is not collateral damage.

    A counter-evidence row is what makes a pair block harder than silence does, so
    retiring a *supporting* claim must not sweep it away: a retract that cleared
    both polarities would relax the gate as a side effect of a decision about the
    positive claim alone. Withdrawing the contradiction stays an explicit call.

    The row is retracted, never deleted, so the decision is what a later
    acquisition and a later confirmation both have to respect. A pair with no live
    row for this reading cannot be vetoed here - there is no claim to retire and no
    provenance to point a veto at - so the result says so instead of reporting a
    decision that was never written. The row's history keeps every withdrawal and,
    with ``reason``, the case for it: a second retraction adds an event instead of
    erasing the first one's actor.
    """
    if not str(actor or "").strip():
        raise ValueError("retracting an identity link needs an actor")
    if polarity not in POLARITIES:
        raise ValueError(f"unknown identity link polarity: {polarity!r}")
    actor, reason = _actor_name(actor), _reason_text(reason or "")
    left, right = pair_key(left_id, right_id)
    rows = _pair_history(conn, left, right, dry_run=dry_run)
    live, retired = _reading_rows(rows, polarity)
    standing = _standing_retractions(rows, polarity)
    result = {"matched": len(live), "retracted": 0,
              "other_polarity_rows_kept": len([row for row in rows
                                               if row["polarity"] != polarity]),
              "already_retracted": len(retired), "standing_retractions": len(standing),
              "standing_after": len(standing),
              "nothing_to_retract": not live, "polarity": polarity,
              "serialized": not dry_run, "writes": not dry_run}
    if dry_run or not live:
        # Nothing carries this reading for this pair: there is no claim to retire and
        # no provenance to attach a veto to, so the answer is the empty report rather
        # than a write that looks like a decision.
        return result
    event = f"{RETRACTION_MARK} {actor}" + (f": {reason}" if reason else "")
    chain = _append_note(live[0]["note"], event)
    # Nothing of this decision is written unless the row can carry the whole history it adds.
    _require_storeable_history(conn, chain)
    match, params = _pair_match(left, right)
    updated = conn.execute(f"""
        UPDATE {LINK_TABLE} SET status = 'retracted', retracted_at = CURRENT_TIMESTAMP,
               actor = %s, note = {NOTE_EVENT_SQL}
        WHERE {match} AND polarity = %s AND status <> 'retracted'
        RETURNING link_id
    """, (actor, chain, *params, polarity)).fetchall()
    result["retracted"] = len(updated)
    result["matched"] = len(updated)
    result["nothing_to_retract"] = not updated
    after = _read_pair_history(conn, left, right)
    _require_written_history(after, {int(row[0]) for row in updated}, chain)
    result["standing_after"] = len(_standing_retractions(after, polarity))
    result.update(_history_report(after, int(live[0]["link_id"])))
    return result


def reinstate_link(conn: Any, left_id: str, right_id: str, *, actor: str, reason: str,
                   polarity: str = POLARITY_SUPPORTS, dry_run: bool = True) -> dict:
    """Undo one withdrawal of a reading - explicitly, by name, and to its end.

    Standing behind :func:`retract_link` is a rule with no exception: a reading of a
    pair an operator withdrew can never be confirmed again. That rule is right for a
    decision and wrong for a mistake, and without a way out the only options are a
    hand-edited row or a permanently blocked pair. So the reversal is a decision of its
    own: it needs an actor, a non-blank reason that lands in the row's history, and the
    same lock as the paths it undoes.

    One call consumes one standing withdrawal, newest first, so a reading withdrawn
    twice needs two named reversals before it can be proof again - and after the last of
    them nothing stands, which is what turns ``retract -> retract -> reinstate ->
    reinstate -> confirm`` into a path instead of a dead end. Nothing is reversed on the
    way: a withdrawal that is still standing keeps blocking, and a pair is never restored
    to proof by this call.

    At most one live claim may carry a reading, because that is the shape the table's
    partial unique index refuses to exceed. When the withdrawal being reversed is not the
    row that carries the reading - because the reading is already live, from an earlier
    reversal or from a payload nobody vetoed - the reversal must not stand up a second live
    claim, so it is recorded on the withdrawal itself: the retired row gains a stamped
    event naming who decided that veto was wrong, and stops being counted as standing.
    Nothing is deleted and no vetoed provenance comes back - :func:`record_assertions`
    still refuses to re-propose a claim an operator retired, the reversed row stays
    ``retracted``, and the claim that carries the reading is untouched, so a human still
    has to confirm it.
    """
    if not str(actor or "").strip():
        raise ValueError("reinstating an identity link needs an actor")
    if polarity not in POLARITIES:
        raise ValueError(f"unknown identity link polarity: {polarity!r}")
    actor, reason = _actor_name(actor), _reason_text(reason)
    if not reason:
        raise ValueError("reinstating an identity link needs a reason naming the mistake")
    left, right = pair_key(left_id, right_id)
    rows = _pair_history(conn, left, right, dry_run=dry_run)
    live, retired = _reading_rows(rows, polarity)
    standing = _standing_retractions(rows, polarity)
    result = {"retracted_rows": len(retired), "standing_retractions": len(standing),
              "reinstated": 0, "reversal_mode": None, "standing_after": len(standing),
              "live_rows_for_reading": len(live),
              "other_polarity_rows_kept": len([row for row in rows
                                               if row["polarity"] != polarity]),
              "nothing_to_reinstate": not standing, "reversed_link_id": None,
              "actor": actor, "reason": reason, "polarity": polarity,
              "serialized": not dry_run, "writes": not dry_run}
    if dry_run or not standing:
        return result
    target = standing[0]
    event = f"{REVERSAL_MARK} {actor}: {reason}"
    if not live:
        # No claim carries the reading, so the reversed row becomes it - as a candidate,
        # never as proof, and still showing when it was withdrawn and by whom.
        chain = _append_note(target["note"], f"{REINSTATEMENT_MARK} {actor}: {reason}")
        _require_storeable_history(conn, chain)
        updated = conn.execute(f"""
            UPDATE {LINK_TABLE} SET status = 'proposed', confirmed_at = NULL, actor = %s,
                   note = {NOTE_EVENT_SQL}
            WHERE link_id = %s AND polarity = %s AND status = 'retracted'
            RETURNING link_id
        """, (actor, chain, int(target["link_id"]), polarity)).fetchall()
        result["reversal_mode"] = "claim-restored"
    else:
        # A live claim already carries the reading, and the table allows only one, so the
        # reversal is written where it is true: on the withdrawal it consumes. That row
        # stays retracted, so its provenance is never re-proposed by an acquisition and the
        # row that carries the reading is left exactly as it was - a candidate that a human
        # still has to confirm, now with its blocker named as reversed.
        chain = _append_note(target["note"], event)
        _require_storeable_history(conn, chain)
        updated = conn.execute(f"""
            UPDATE {LINK_TABLE} SET actor = %s, note = {NOTE_EVENT_SQL}
            WHERE link_id = %s AND status = 'retracted'
            RETURNING link_id
        """, (actor, chain, int(target["link_id"]))).fetchall()
        result["reversal_mode"] = "recorded-on-retracted-row"
    result["reinstated"] = len(updated)
    result["nothing_to_reinstate"] = not updated
    result["reversed_link_id"] = int(target["link_id"]) if updated else None
    after = _read_pair_history(conn, left, right)
    _require_written_history(after, {int(row[0]) for row in updated}, chain)
    result["standing_after"] = len(_standing_retractions(after, polarity))
    result.update(_history_report(after, int(target["link_id"])))
    return result


def new_link_note() -> str:
    """A label for an operator-written batch, so history stays attributable."""
    return "manual-" + uuid.uuid4().hex[:12]
