"""Dry-run recognition of cross-provider (StashDB/FansDB) identity duplicates.

The face-alias audit (``docs/local/raport-ml-alias-audit-2412.md``) showed that
most face-gate conflicts are structural: the same person exists as two active
catalog rows, one per provider synchronizer.  This module finds those pairs
*without touching them*: it scores persisted evidence and reports aggregates
about what the evidence proves and what it would change for the conflict gate.

The policy this module enforces is deliberate:

* name equality, alias overlap and face similarity generate candidates only --
  they never produce a duplicate verdict on their own;
* a verdict requires an independent cross-provider link: provider-asserted
  scene credits or profile backlinks at id level, or an executed operator
  merge decision (:data:`SUFFICIENT_KINDS`);
* contradictions (co-star credits, retracted decisions), ambiguous name
  bindings (homonyms) and many-to-one shapes abstain instead of guessing;
* evidence that does not span the two providers is dropped;
* nothing here writes, merges, re-casts, flags or relaxes a gate.  Every entry
  point is a pure function over records that callers loaded read-only.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from common.cast_merge import flatten_name
from common.performer_alias_names import canonical_name
from common.performer_catalog import normalize_name

PROVIDERS = frozenset({"stashdb", "fansdb"})

# Independent, cross-provider assertions. One of these links a pair; a name,
# alias or face match never does.
SUFFICIENT_KINDS = frozenset({
    "scene_co_credit",       # both providers' scene metadata credit the rows by id
    "profile_backlink_id",   # a profile URL inside one provider names the peer id
    "operator_decision",     # an executed, unreversed merge bound the two rows
    "shared_provider_person_ref",  # one external provider credits its own person
                                   # id on both rows: asserted by ids, not by a name
})
# Corroboration only; a pair resting on these stays an abstention.
SUPPORTING_KINDS = frozenset({
    "face_lookalike_group",
    "profile_backlink_name_joined",
    "shared_approved_alias",
})
# Explicit counter-evidence; always beats any positive signal.
NEGATIVE_KINDS = frozenset({"co_star_credit", "operator_reversal"})
# Non-unique name bindings: the decision exists but does not resolve to one
# row per side, so the pair is demoted to abstention, never to a link.
VETO_KINDS = frozenset({"ambiguous_binding"})

_NEGATIVE_PRIORITY = ("co_star_credit", "operator_reversal")

VERDICT_LINK = "link"
VERDICT_ABSTAIN = "abstain"
VERDICT_CONFLICT = "conflict"


@dataclass(frozen=True)
class EvidenceRecord:
    """One persisted assertion about a catalog row pair (catalog row ids)."""

    kind: str
    left_id: str
    right_id: str

    def pair_key(self) -> tuple[str, str]:
        left, right = str(self.left_id), str(self.right_id)
        return (left, right) if left <= right else (right, left)


def pair_key(left_id: str, right_id: str) -> tuple[str, str]:
    left, right = str(left_id), str(right_id)
    return (left, right) if left <= right else (right, left)


def index_rows(rows: Iterable[dict], providers: frozenset[str] | None = PROVIDERS,
               ) -> dict[str, dict]:
    """Active catalog rows by id; ``None`` keeps every provider (gate-space)."""
    indexed: dict[str, dict] = {}
    for row in rows:
        row_id = str(row.get("id") or "")
        if not row_id:
            continue
        if not bool(row.get("active", True)):
            continue
        if providers is not None and str(row.get("source") or "") not in providers:
            continue
        indexed[row_id] = row
    return indexed


def index_alias_rows(alias_rows: Iterable[dict]) -> dict[str, list[tuple[str, str]]]:
    """Approved alias text + normalized key per catalog row."""
    by_row: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for alias in alias_rows:
        if not bool(alias.get("approved", True)):
            continue
        performer_id = str(alias.get("performer_id") or "")
        text = str(alias.get("alias") or "").strip()
        key = str(alias.get("normalized") or "") or normalize_name(text)
        if performer_id and text:
            by_row[performer_id].append((text, key))
    return dict(by_row)


def _name_index(rows_by_id: dict[str, dict]) -> dict[str, list[str]]:
    """lower(btrim(name)) -> row ids, mirroring the gate's name-conflict test."""
    index: dict[str, list[str]] = defaultdict(list)
    for row_id, row in rows_by_id.items():
        key = str(row.get("name") or "").strip().lower()
        if key:
            index[key].append(row_id)
    return dict(index)


def _alias_index(rows_by_id: dict[str, dict], aliases_by_row: dict[str, list[tuple[str, str]]],
                 ) -> dict[str, list[str]]:
    """normalized alias -> row ids, mirroring the gate's alias-conflict test."""
    index: dict[str, list[str]] = defaultdict(list)
    for row_id, aliases in aliases_by_row.items():
        if row_id not in rows_by_id:
            continue
        for _, key in aliases:
            if key:
                index[key].append(row_id)
    return dict(index)


def _cross_candidate_pairs(rows_by_id: dict[str, dict], name_index: dict[str, list[str]],
                           alias_index: dict[str, list[str]], ) -> dict[tuple[str, str], set[str]]:
    """Candidate pairs from name and alias space only -- never conclusions."""
    candidates: dict[tuple[str, str], set[str]] = {}
    for ids in name_index.values():
        for index, left in enumerate(ids):
            left_source = str(rows_by_id[left].get("source"))
            for right in ids[index + 1:]:
                if str(rows_by_id[right].get("source")) == left_source:
                    continue
                candidates.setdefault(pair_key(left, right), set()).add("name_duplicate")
    for ids in alias_index.values():
        for index, left in enumerate(ids):
            left_source = str(rows_by_id[left].get("source"))
            for right in ids[index + 1:]:
                if str(rows_by_id[right].get("source")) == left_source:
                    continue
                key = pair_key(left, right)
                classes = candidates.setdefault(key, set())
                if "name_duplicate" not in classes:
                    classes.add("alias_overlap")
    return candidates


def _new_pair_state(classes: set[str]) -> dict[str, Any]:
    return {"classes": set(classes), "sufficient": set(), "supporting": set(),
            "negative": set(), "veto": False}


def analyze_identities(rows: Iterable[dict], evidence: Iterable[EvidenceRecord],
                       alias_rows: Iterable[dict] = ()) -> dict:
    """Score every candidate/linked pair and return per-pair results plus aggregates.

    Pure and read-only: the caller supplies catalog rows, approved alias rows
    and evidence records; nothing is derived from live services or written back.
    """
    rows_by_id = index_rows(rows)
    aliases_by_row = index_alias_rows(alias_rows)
    name_index = _name_index(rows_by_id)
    alias_index = _alias_index(rows_by_id, aliases_by_row)
    pairs = {key: _new_pair_state(classes)
             for key, classes in _cross_candidate_pairs(rows_by_id, name_index, alias_index).items()}

    dropped: dict[str, int] = defaultdict(int)
    for record in evidence:
        kind = str(record.kind)
        left, right = str(record.left_id), str(record.right_id)
        if left not in rows_by_id or right not in rows_by_id or left == right:
            dropped["missing_or_inactive_row"] += 1
            continue
        left_source = str(rows_by_id[left].get("source"))
        right_source = str(rows_by_id[right].get("source"))
        if left_source == right_source:
            dropped["same_provider"] += 1
            continue
        if kind not in SUFFICIENT_KINDS | SUPPORTING_KINDS | NEGATIVE_KINDS | VETO_KINDS:
            dropped["unknown_kind"] += 1
            continue
        state = pairs.setdefault(record.pair_key(), _new_pair_state(set()))
        if kind in SUFFICIENT_KINDS:
            state["sufficient"].add(kind)
        elif kind in SUPPORTING_KINDS:
            state["supporting"].add(kind)
        elif kind in NEGATIVE_KINDS:
            state["negative"].add(kind)
        else:
            state["veto"] = True

    results: list[dict] = []
    for (left, right), state in sorted(pairs.items()):
        verdict, reason = _base_verdict(state)
        results.append({"left": left, "right": right, "verdict": verdict, "reason": reason,
                        "classes": sorted(state["classes"]),
                        "sufficient": sorted(state["sufficient"]),
                        "supporting": sorted(state["supporting"])})
    _resolve_tentative_links(results)
    return {"pairs": results, "dropped_evidence": dict(dropped),
            "summary": summarize_pairs(results, rows_by_id, dict(dropped))}


def _base_verdict(state: dict[str, Any]) -> tuple[str, str]:
    if state["negative"]:
        reason = next(kind for kind in _NEGATIVE_PRIORITY if kind in state["negative"])
        return VERDICT_CONFLICT, reason
    if state["veto"]:
        return VERDICT_ABSTAIN, "homonym_ambiguous_binding"
    if state["sufficient"]:
        return "tentative", "sufficient_evidence"
    if state["supporting"]:
        return VERDICT_ABSTAIN, "support_only"
    return VERDICT_ABSTAIN, "no_independent_evidence"


def _resolve_tentative_links(results: list[dict]) -> None:
    """A node may hold at most one sufficient link; anything wider abstains."""
    degree: dict[str, int] = defaultdict(int)
    for item in results:
        if item["verdict"] == "tentative":
            degree[item["left"]] += 1
            degree[item["right"]] += 1
    for item in results:
        if item["verdict"] != "tentative":
            continue
        if degree[item["left"]] > 1 or degree[item["right"]] > 1:
            item["verdict"] = VERDICT_ABSTAIN
            item["reason"] = "many_to_one"
        else:
            item["verdict"] = VERDICT_LINK
            item["reason"] = ("linked_with_support" if item["supporting"]
                              else "linked_by_evidence_only")


def linked_pairs(results: list[dict]) -> frozenset[tuple[str, str]]:
    return frozenset(pair_key(item["left"], item["right"]) for item in results
                     if item["verdict"] == VERDICT_LINK)


def summarize_pairs(results: list[dict], rows_by_id: dict[str, dict],
                    dropped: dict[str, int]) -> dict:
    """Aggregate-only view: counts by verdict, reason, candidate class, evidence."""
    by_source = defaultdict(int)
    for row in rows_by_id.values():
        by_source[str(row.get("source"))] += 1
    verdicts: dict[str, Any] = defaultdict(int)
    abstain_reasons: dict[str, int] = defaultdict(int)
    conflict_reasons: dict[str, int] = defaultdict(int)
    classes: dict[str, int] = defaultdict(int)
    sufficient_kinds: dict[str, int] = defaultdict(int)
    supporting_kinds: dict[str, int] = defaultdict(int)
    links_with_support = 0
    for item in results:
        for kind in item["classes"]:
            classes[kind] += 1
        for kind in item["sufficient"]:
            sufficient_kinds[kind] += 1
        for kind in item["supporting"]:
            supporting_kinds[kind] += 1
        verdicts[item["verdict"]] += 1
        if item["verdict"] == VERDICT_ABSTAIN:
            abstain_reasons[item["reason"]] += 1
        elif item["verdict"] == VERDICT_CONFLICT:
            conflict_reasons[item["reason"]] += 1
        elif item["supporting"]:
            links_with_support += 1
    return {
        "active_cross_provider_rows": dict(sorted(by_source.items())),
        "candidate_pairs": len(results),
        "candidate_classes": dict(sorted(classes.items())),
        "verdicts": dict(sorted(verdicts.items())),
        "abstain_reasons": dict(sorted(abstain_reasons.items())),
        "conflict_reasons": dict(sorted(conflict_reasons.items())),
        "sufficient_evidence_kinds": dict(sorted(sufficient_kinds.items())),
        "supporting_evidence_kinds": dict(sorted(supporting_kinds.items())),
        "links_with_supporting_evidence": links_with_support,
        "dropped_evidence": dict(sorted(dropped.items())),
    }


# ---------------------------------------------------------------------------
# Conflict-gate impact model
# ---------------------------------------------------------------------------


def gate_conflict_hits(target_id: str, rows_by_id: dict[str, dict],
                       aliases_by_row: dict[str, list[tuple[str, str]]],
                       name_index: dict[str, list[str]], alias_index: dict[str, list[str]],
                       alias_map: dict[str, str], ) -> dict[str, set[str]] | None:
    """Port of ``face_cast_auto._resolve_performer``'s conflict test (read-only).

    Returns the hitting row ids per conflict kind, or ``None`` when the target
    row itself cannot be evaluated (missing/inactive/unnamed).
    """
    row = rows_by_id.get(target_id)
    if row is None or not bool(row.get("active", True)):
        return None
    raw_name = str(row.get("name") or "").strip()
    canonical = canonical_name(raw_name, alias_map) or raw_name
    if not canonical:
        return None
    name_keys = [flatten_name(canonical), flatten_name(raw_name)]
    alias_keys = {flatten_name(canonical), flatten_name(raw_name)}
    for text, normalized in aliases_by_row.get(target_id, ()):
        alias_keys.add(flatten_name(text))
        if normalized:
            alias_keys.add(flatten_name(normalized))
    alias_keys.discard("")
    name_hits = {hit for key in name_keys for hit in name_index.get(key, ())
                 if hit != target_id}
    alias_hits = {hit for key in alias_keys for hit in alias_index.get(key, ())
                  if hit != target_id}
    return {"conflict_name": name_hits, "conflict_alias": alias_hits}


def conflict_hits_for_connection(conn, performer_id: str, *,
                                 use_links: bool | None = None,
                                 use_scope: bool | None = None) -> dict:
    """The live gate's own conflict judgement, on a real connection.

    :func:`gate_conflict_hits` is a re-implementation over an in-memory snapshot
    and can only ever approximate the writer. This wrapper calls the same
    evaluator the auto-cast gate calls (``common.performer_identity_conflicts``),
    so a dry run reports the classification, the attribution and the verdict the
    writer would actually produce -- including whether a durable
    ``performer_identity_links`` record or the bound-alias scoping explains a hit.
    """
    from common.performer_identity_conflicts import evaluate_identity_conflicts

    return evaluate_identity_conflicts(conn, performer_id, use_links=use_links,
                                       use_scope=use_scope)


def conflict_gate_impact(targets: Iterable[str], rows: Iterable[dict],
                         alias_rows: Iterable[dict], alias_map: dict[str, str],
                         links: Iterable[tuple[str, str]], pair_classes: Iterable[dict] = (),
                         ) -> dict:
    """Aggregates: which gate conflicts the recognized duplicates explain.

    A hit stays blocking unless the hitting row is a *linked* duplicate of the
    target; unverified name twins keep blocking (abstention is the safe state).
    ``pair_classes`` lets the caller attribute remaining blockers to candidate
    classes (from :func:`analyze_identities` results).
    """
    rows_by_id = index_rows(rows, providers=None)
    aliases_by_row = index_alias_rows(alias_rows)
    name_index = _name_index(rows_by_id)
    alias_index = _alias_index(rows_by_id, aliases_by_row)
    linked: dict[str, set[str]] = defaultdict(set)
    for left, right in links:
        linked[left].add(right)
        linked[right].add(left)
    candidate_names: set[tuple[str, str]] = set()
    candidate_aliases: set[tuple[str, str]] = set()
    for item in pair_classes:
        if "name_duplicate" in item.get("classes", ()):
            candidate_names.add(pair_key(item["left"], item["right"]))
        if "alias_overlap" in item.get("classes", ()):
            candidate_aliases.add(pair_key(item["left"], item["right"]))

    stats = {"targets_total": 0, "targets_unavailable": 0,
             "blocked_before": 0, "blocked_after": 0, "would_pass_before": 0,
             "would_pass_after": 0, "explained_conflict_targets": 0,
             "still_blocked_by_unverified_name_duplicate": 0,
             "still_blocked_by_unverified_alias_overlap": 0,
             "still_blocked_by_true_ambiguity": 0,
             "name_conflicts_before": 0, "name_conflicts_explained": 0,
             "alias_conflicts_before": 0, "alias_conflicts_explained": 0}
    for target in targets:
        target = str(target)
        hits = gate_conflict_hits(target, rows_by_id, aliases_by_row,
                                  name_index, alias_index, alias_map)
        stats["targets_total"] += 1
        if hits is None:
            stats["targets_unavailable"] += 1
            continue
        partners = linked.get(target, frozenset())
        name_remaining = hits["conflict_name"] - partners
        alias_remaining = hits["conflict_alias"] - partners
        blocked_before = bool(hits["conflict_name"] or hits["conflict_alias"])
        blocked_after = bool(name_remaining or alias_remaining)
        stats["name_conflicts_before"] += len(hits["conflict_name"])
        stats["alias_conflicts_before"] += len(hits["conflict_alias"])
        stats["name_conflicts_explained"] += len(hits["conflict_name"]) - len(name_remaining)
        stats["alias_conflicts_explained"] += len(hits["conflict_alias"]) - len(alias_remaining)
        if blocked_before:
            stats["blocked_before"] += 1
        else:
            stats["would_pass_before"] += 1
        if blocked_after:
            stats["blocked_after"] += 1
            _attribute_remaining(target, name_remaining, alias_remaining,
                                 candidate_names, candidate_aliases, stats)
        else:
            stats["would_pass_after"] += 1
            if blocked_before:
                stats["explained_conflict_targets"] += 1
    return stats


def _attribute_remaining(target: str, name_remaining: set[str], alias_remaining: set[str],
                         candidate_names: set[tuple[str, str]],
                         candidate_aliases: set[tuple[str, str]], stats: dict[str, int]) -> None:
    """Classify each remaining blocker by its candidate class; buckets may overlap."""
    buckets = set()
    for hit in name_remaining | alias_remaining:
        key = pair_key(target, hit)
        if key in candidate_names:
            buckets.add("still_blocked_by_unverified_name_duplicate")
        elif key in candidate_aliases:
            buckets.add("still_blocked_by_unverified_alias_overlap")
        else:
            buckets.add("still_blocked_by_true_ambiguity")
    for bucket in buckets:
        stats[bucket] += 1
