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
  credits both rows as two people blocks harder than silence does.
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

# The kinds a confirmed row may carry; every one asserts two provider-native ids.
LINK_KINDS = frozenset({
    "scene_co_credit",             # one scene's credit list bound both rows
    "profile_backlink_id",         # a stored provider URL names the peer's own id
    "operator_decision",           # a merge recorded with catalogue row ids
    "shared_provider_person_ref",  # one external provider person id, two rows
})
CROSS_SOURCES = frozenset({"stashdb", "fansdb"})
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER_REF_RE = re.compile(r"^(stashdb|fansdb|theporndb|tpdb):(.+)$")
_MAX_ASSERTIONS = 20000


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
    stats = {"reference_rows": 0, "groups": 0, "single_sided": 0, "same_provider": 0,
             "claims": 0}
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
        if len(members) != 2:
            continue
        stats["groups"] += 1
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
        if len(members) == 2:
            stats["single_sided"] += 0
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
    decision. Nothing here merges catalogue rows, edits a cast or touches a
    manual change: it only records a claim about two ids and its provenance.
    """
    actor = str(actor or "").strip()
    if confirm:
        raise ValueError("record only proposes evidence; confirm each pair separately")
    if not dry_run and str(conn.execute("SHOW transaction_read_only").fetchone()[0]) == "on":
        raise ValueError("refusing to write inside a read-only transaction")

    stats = {"seen": len(assertions), "invalid": 0, "written": 0, "already_present": 0,
             "conflict_skipped": 0, "confirmed": 0, "proposed": 0}
    existing = {(a, b, polarity) for a, b, polarity, _, _ in _all_live(conn)}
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


def _pair_rows(conn: Any, left: str, right: str, *, dry_run: bool) -> list:
    """Serialize review against record/retract and inspect every live polarity."""
    if not dry_run:
        conn.execute(f"LOCK TABLE {LINK_TABLE} IN SHARE ROW EXCLUSIVE MODE")
    return _rows(conn, f"""
        SELECT left_performer_id, right_performer_id, polarity, status, evidence_kind
        FROM {LINK_TABLE} WHERE status <> 'retracted'
          AND left_performer_id = %s AND right_performer_id = %s
    """, (left, right))


def confirm_link(conn: Any, left_id: str, right_id: str, *, actor: str,
                 dry_run: bool = True) -> dict:
    """Promote an acquired candidate to proof - only ever a human decision.

    The candidate must already exist with its provenance, so a confirmation
    cannot invent evidence: the row that becomes ``confirmed`` was produced by
    :func:`collect_link_assertions` from a persisted provider payload or from an
    executed merge. A pair with standing counter-evidence is refused.
    """
    if not str(actor or "").strip():
        raise ValueError("confirming an identity link needs an actor")
    left, right = pair_key(left_id, right_id)
    live = _pair_rows(conn, left, right, dry_run=dry_run)
    polarities = {str(row[2]) for row in live}
    result = {"candidates": len(live), "matched": 0, "confirmed": 0,
              "blocked_by_counter_evidence": 0, "writes": not dry_run}
    if not live:
        return result
    if {provider_of(left), provider_of(right)} != CROSS_SOURCES:
        raise ValueError("confirmation needs one id from each provider")
    if len(polarities) != 1 or any(
            row[2] == POLARITY_SUPPORTS and row[4] == "scene_co_credit" for row in live):
        # Both readings of this pair are recorded; promoting either one would
        # silently pick a side of a contradiction.
        result["blocked_by_counter_evidence"] = len(live)
        return result
    polarity = POLARITY_SUPPORTS if POLARITY_SUPPORTS in polarities else POLARITY_CONTRADICTS
    result["matched"] = sum(row[3] == STATUS_PROPOSED for row in live)
    if dry_run:
        return result
    rows = conn.execute(f"""
        UPDATE {LINK_TABLE} SET status = 'confirmed', confirmed_at = CURRENT_TIMESTAMP,
               actor = %s
        WHERE left_performer_id = %s AND right_performer_id = %s
          AND polarity = %s AND status = 'proposed'
        RETURNING link_id
    """, (str(actor).strip(), left, right, polarity)).fetchall()
    result["confirmed"] = len(rows)
    return result


def retract_link(conn: Any, left_id: str, right_id: str, *, actor: str,
                 dry_run: bool = True) -> dict:
    """Withdraw a live claim; the pair goes back to blocking on its own merits."""
    if not str(actor or "").strip():
        raise ValueError("retracting an identity link needs an actor")
    left, right = pair_key(left_id, right_id)
    live = _pair_rows(conn, left, right, dry_run=dry_run)
    if dry_run:
        return {"matched": len(live), "retracted": 0, "writes": False}
    rows = conn.execute(f"""
        UPDATE {LINK_TABLE} SET status = 'retracted', retracted_at = CURRENT_TIMESTAMP,
               actor = %s, note = 'retracted by operator'
        WHERE left_performer_id = %s AND right_performer_id = %s AND status <> 'retracted'
        RETURNING link_id
    """, (str(actor).strip(), left, right)).fetchall()
    return {"matched": len(rows), "retracted": len(rows), "writes": True}


def new_link_note() -> str:
    """A label for an operator-written batch, so history stays attributable."""
    return "manual-" + uuid.uuid4().hex[:12]
