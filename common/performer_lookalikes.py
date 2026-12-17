"""Group the reference galleries that an automatic matcher must not decide.

A gallery centroid is an average, so two different performers can end up closer
than the threshold used inside one gallery. Where that happens an automatic
decision is unsafe even with a margin, because a face of one person can score
higher against the other person's vector. This module builds those groups from
the stored galleries so the decision layer can abstain for all of them.

A pair joins a group when either signal crosses its threshold: the centroid
cosine, or the median cosine between the two galleries' own photos, which catches
pairs that look alike photo by photo rather than only after averaging. Grouping
is transitive, so a chain of overlapping pairs becomes one group.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

import numpy as np

DEFAULT_CENTROID_THRESHOLD = 0.60
DEFAULT_INDIVIDUAL_THRESHOLD = 0.45


def unit(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def gallery_matrix(vectors: list[tuple[bytes, int]]) -> np.ndarray:
    """Row-normalized embeddings of one gallery, or an empty matrix."""
    if not vectors:
        return np.zeros((0, 0), dtype=np.float32)
    return np.asarray(
        [unit(np.frombuffer(blob, dtype="<f4").astype(np.float32).reshape(dimensions))
         for blob, dimensions in vectors], dtype=np.float32)


def pair_reasons(pair: dict, centroid_threshold: float = DEFAULT_CENTROID_THRESHOLD,
                 individual_threshold: float = DEFAULT_INDIVIDUAL_THRESHOLD) -> list[str]:
    """Which signals mark this pair as indistinguishable, if any."""
    reasons = []
    if pair["centroid_cosine"] >= centroid_threshold:
        reasons.append(f"centroid>={centroid_threshold}")
    individual = pair["individual_median"]
    if individual is not None and individual >= individual_threshold:
        reasons.append(f"individual_median>={individual_threshold}")
    return reasons


def build_groups(members: list[str], pairs: Iterable[dict], *,
                 centroid_threshold: float = DEFAULT_CENTROID_THRESHOLD,
                 individual_threshold: float = DEFAULT_INDIVIDUAL_THRESHOLD) -> list[dict]:
    """Union performer pairs that either signal marks as indistinguishable.

    ``pairs`` may be any iterable: a catalog-wide comparison is quadratic, so the
    caller streams the pairs and only the flagged ones are kept here.
    """
    parent = {member: member for member in members}

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    grouped_pairs = []
    for pair in pairs:
        reasons = pair_reasons(pair, centroid_threshold, individual_threshold)
        if not reasons:
            continue
        union(pair["a"], pair["b"])
        grouped_pairs.append({**pair, "reasons": reasons})

    buckets: dict[str, list[dict]] = defaultdict(list)
    for pair in grouped_pairs:
        buckets[find(pair["a"])].append(pair)

    groups = []
    for bucket in buckets.values():
        involved = sorted({pair["a"] for pair in bucket} | {pair["b"] for pair in bucket})
        groups.append({
            "members": involved,
            "size": len(involved),
            "max_centroid_cosine": round(max(pair["centroid_cosine"] for pair in bucket), 4),
            "max_individual_median": round(
                max((pair["individual_median"] or 0.0) for pair in bucket), 4),
            "reasons": sorted({reason for pair in bucket for reason in pair["reasons"]}),
        })
    groups.sort(key=lambda group: (group["size"], group["max_centroid_cosine"]), reverse=True)
    return groups


def store_exclusions(conn, groups: list[dict], *, centroid_threshold: float,
                     individual_threshold: float, gallery_count: int) -> int:
    """Replace the stored audit with ``groups``; returns the number of members kept.

    The decision layer reads this table instead of comparing every gallery with
    every other one on each reload, so one catalog job pays the quadratic cost and
    the film worker only pays a primary-key scan. The audit row is written even
    when no group was found, so "audited, nothing to exclude" never looks like
    "never audited" and never falls back to the slow comparison.
    """
    members_written = 0
    groups = list(groups or [])
    conn.execute(
        """
        INSERT INTO performer_lookalike_audits
            (audit_key, gallery_count, group_count, member_count,
             centroid_threshold, individual_threshold)
        VALUES ('latest', %s, %s, %s, %s, %s)
        ON CONFLICT (audit_key) DO UPDATE SET
            computed_at = CURRENT_TIMESTAMP,
            gallery_count = EXCLUDED.gallery_count,
            group_count = EXCLUDED.group_count,
            member_count = EXCLUDED.member_count,
            centroid_threshold = EXCLUDED.centroid_threshold,
            individual_threshold = EXCLUDED.individual_threshold
        """,
        (int(gallery_count), len(groups),
         sum(len(group.get("members") or []) for group in groups),
         float(centroid_threshold), float(individual_threshold)),
    )
    conn.execute("DELETE FROM performer_lookalike_exclusions")
    for index, group in enumerate(groups, start=1):
        reasons = [str(reason) for reason in group.get("reasons") or []]
        for member in group.get("members") or []:
            conn.execute(
                """
                INSERT INTO performer_lookalike_exclusions (performer_id, group_label, reasons)
                VALUES (%s, %s, %s)
                """,
                (str(member), f"group-{index}", reasons),
            )
            members_written += 1
    return members_written


def load_exclusions(conn) -> tuple[set[str], dict[str, object]]:
    """Excluded performer ids plus the audit metadata; both empty when unaudited."""
    audit = conn.execute(
        """
        SELECT computed_at, gallery_count, group_count, member_count,
               centroid_threshold, individual_threshold
        FROM performer_lookalike_audits WHERE audit_key = 'latest'
        """
    ).fetchone()
    if audit is None:
        return set(), {}
    excluded = {str(row[0]) for row in conn.execute(
        "SELECT performer_id FROM performer_lookalike_exclusions").fetchall()}
    meta = {
        "computed_at": audit[0],
        "gallery_count": int(audit[1]),
        "group_count": int(audit[2]),
        "member_count": int(audit[3]),
        "centroid_threshold": float(audit[4]),
        "individual_threshold": float(audit[5]),
    }
    return excluded, meta


def audit_freshness(conn) -> dict:
    """Whether the stored audit still describes the catalog it was computed on.

    The audit is the proof the decision layer leans on: it says which performers
    an automatic matcher must abstain from. A ready or incomplete gallery built or
    re-pointed after the audit was never compared with its peers, whereas
    ``no_vector`` rows carry no embedding centroid and cannot trigger lookalike
    grouping. Returns ``audit_is_stale`` plus counts separating ready vs
    ``no_vector`` galleries.
    """
    row = conn.execute(
        "WITH a AS ("
        "    SELECT max(computed_at) AS t, max(gallery_count) AS gc FROM performer_lookalike_audits"
        ")"
        " SELECT a.t,"
        "        a.gc,"
        "        count(*) FILTER (WHERE g.status <> 'no_vector' AND g.built_at > a.t),"
        "        count(*) FILTER (WHERE g.status <> 'no_vector' AND g.reference_set_updated_at > a.t),"
        "        count(*) FILTER (WHERE g.status = 'ready'),"
        "        count(*) FILTER (WHERE g.status = 'no_vector'),"
        "        count(*) FILTER (WHERE g.status = 'no_vector' AND g.built_at > a.t),"
        "        count(*) FILTER (WHERE g.status = 'ready' AND g.built_at > a.t)"
        " FROM performer_reference_galleries g, a GROUP BY a.t, a.gc"
    ).fetchone()
    audited_at, audited_gc, built_after, refs_after, ready, no_vector, no_vec_after, ready_built_after = (
        row if row else (None, 0, 0, 0, 0, 0, 0, 0)
    )
    if audited_at is None:
        return {
            "audited_at": None,
            "audit_is_stale": True,
            "reason": "never_audited",
            "audited_gallery_count": 0,
            "ready_count_mismatch": False,
            "galleries_built_after_audit": 0,
            "galleries_updated_after_audit": 0,
            "ready_galleries": int(ready or 0),
            "no_vector_galleries": int(no_vector or 0),
            "ready_galleries_built_after_audit": 0,
        }
    built_after = int(built_after or 0)
    refs_after = int(refs_after or 0)
    ready_count = int(ready or 0)
    audited_count = int(audited_gc or 0)
    degraded_ready = bool(int(no_vec_after or 0) > 0 and ready_count < audited_count)
    stale = bool(built_after or refs_after or degraded_ready)
    reason = (
        "ready_gallery_lost_or_degraded" if degraded_ready
        else ("galleries_changed_after_audit" if stale else "current")
    )
    return {
        "audited_at": str(audited_at),
        "audit_is_stale": stale,
        "reason": reason,
        "audited_gallery_count": audited_count,
        "ready_count_mismatch": ready_count != audited_count,
        "galleries_built_after_audit": built_after,
        "galleries_updated_after_audit": refs_after,
        "ready_galleries": ready_count,
        "no_vector_galleries": int(no_vector or 0),
        "ready_galleries_built_after_audit": int(ready_built_after or 0),
    }
