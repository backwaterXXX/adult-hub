#!/usr/bin/env python3
"""Find performers whose reference galleries cannot be told apart.

Usage:
    python3 tools/find_performer_lookalikes.py --top 10

A gallery centroid is an average, so two different performers can end up closer
than the threshold used inside one gallery. Where that happens an automatic
decision is unsafe even with a margin, because a face of one person can score
higher against the other person's vector. This tool reads the stored galleries,
groups the ones that overlap, and prints the groups an automatic matcher must
treat as ``no result``.

A pair joins a group when either signal crosses its threshold:

* centroid cosine >= ``--centroid-threshold`` (default 0.60), or
* median cosine between the two galleries' own photos >= ``--individual-threshold``
  (default 0.45), which catches pairs that look alike photo by photo rather
  than only after averaging.

Grouping is transitive, so a chain of overlapping pairs becomes one group.
The tool only reads PostgreSQL. It prints similarity statistics and performer
ids; no vectors, image bytes or source URLs.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above


from common.performer_lookalikes import (  # noqa: E402
    build_groups, gallery_matrix, store_exclusions, unit,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--centroid-threshold", type=float, default=0.60)
    parser.add_argument("--individual-threshold", type=float, default=0.45)
    parser.add_argument("--top", type=int, default=10, help="How many groups to print")
    parser.add_argument("--apply", action="store_true",
                        help="Store the groups so the film worker reads them instead of recomputing")
    args = parser.parse_args(argv)

    if not 0.0 < args.centroid_threshold <= 1.0:
        parser.error("--centroid-threshold must be above 0 and at most 1")
    if not 0.0 < args.individual_threshold <= 1.0:
        parser.error("--individual-threshold must be above 0 and at most 1")

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        rows = conn.execute("""
            SELECT g.performer_id, c.name, g.centroid, g.embedding_dimensions
            FROM performer_reference_galleries AS g
            JOIN performer_catalog AS c ON c.id = g.performer_id
            WHERE g.status = 'ready'
            ORDER BY g.performer_id
        """).fetchall()
        if len(rows) < 2:
            print(json.dumps({"ok": False, "error_type": "TooFewReadyGalleries"}, sort_keys=True))
            return 1

        ids = [str(row[0]) for row in rows]
        names = {str(row[0]): str(row[1]) for row in rows}
        centroids = np.asarray(
            [unit(np.frombuffer(row[2], dtype="<f4").astype(np.float32).reshape(row[3]))
             for row in rows], dtype=np.float32)

        # One query for every gallery's photos, so the pair loop stays in memory.
        photos: dict[str, list[tuple[bytes, int]]] = defaultdict(list)
        for performer_id, blob, dimensions in conn.execute(
                "SELECT performer_id, embedding, embedding_dimensions "
                "FROM performer_reference_embeddings WHERE performer_id = ANY(%s)", (ids,)):
            photos[str(performer_id)].append((blob, dimensions))
        matrices = {performer_id: gallery_matrix(photos[performer_id]) for performer_id in ids}

        centroid_similarity = centroids @ centroids.T
        compared = 0

        def scored_pairs():
            # Stream the quadratic comparison: only flagged pairs are kept by the
            # grouping, so memory stays flat instead of holding millions of dicts.
            nonlocal compared
            for left in range(len(ids)):
                left_matrix = matrices[ids[left]]
                for right in range(left + 1, len(ids)):
                    right_matrix = matrices[ids[right]]
                    individual = None
                    if len(left_matrix) and len(right_matrix):
                        individual = float(np.median(left_matrix @ right_matrix.T))
                    compared += 1
                    yield {
                        "a": ids[left],
                        "b": ids[right],
                        "centroid_cosine": float(centroid_similarity[left, right]),
                        "individual_median": individual,
                    }

        groups = build_groups(ids, scored_pairs(),
                              centroid_threshold=args.centroid_threshold,
                              individual_threshold=args.individual_threshold)
        excluded = sorted({member for group in groups for member in group["members"]})
        stored = None
        if args.apply:
            stored = store_exclusions(
                conn, groups,
                centroid_threshold=args.centroid_threshold,
                individual_threshold=args.individual_threshold,
                gallery_count=len(rows))
            conn.commit()
        print(json.dumps({
            "ok": True,
            "mode": "apply" if args.apply else "dry_run",
            "stored_members": stored,
            "galleries": len(rows),
            "pairs_compared": compared,
            "centroid_threshold": args.centroid_threshold,
            "individual_threshold": args.individual_threshold,
            "groups_total": len(groups),
            "performers_in_groups": len(excluded),
            "groups": [
                {**group,
                 "members": [{"performer_id": member, "name": names[member]}
                             for member in group["members"]]}
                for group in groups[:args.top]
            ],
            "excluded_performer_ids": excluded,
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
