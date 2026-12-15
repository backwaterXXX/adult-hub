#!/usr/bin/env python3
"""Report the state and quality of the local performer reference galleries.

Usage:
    python3 tools/audit_reference_galleries.py

The tool only reads PostgreSQL. It prints a single JSON object with the
gallery status counts, the coherence of each ready gallery, the strongest
similarities between different performers' centroids, the per-source share of
accepted references, and why the remaining profiles abstained. Embeddings and
centroids are summarised as similarity statistics; no vectors, image bytes or
source URLs are printed.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import statistics
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above


def _vector(blob: bytes, dimensions: int) -> np.ndarray:
    return np.frombuffer(blob, dtype="<f4").astype(np.float32).reshape(dimensions)


def _round(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)


def _coherence(conn, galleries: list[tuple]) -> list[dict]:
    """Median and minimum pairwise cosine inside each ready gallery."""
    report = []
    for performer_id, name, centroid, dimensions in galleries:
        rows = conn.execute(
            "SELECT embedding FROM performer_reference_embeddings WHERE performer_id=%s",
            (performer_id,),
        ).fetchall()
        if len(rows) < 2:
            continue
        matrix = np.asarray([_vector(row[0], dimensions) for row in rows], dtype=np.float32)
        similarities = matrix @ matrix.T
        pairs = [float(similarities[left, right])
                 for left in range(len(matrix)) for right in range(left + 1, len(matrix))]
        mean = matrix.mean(axis=0)
        report.append({
            "performer_id": performer_id,
            "name": name,
            "references": len(rows),
            "pairwise_cosine_median": _round(statistics.median(pairs)),
            "pairwise_cosine_minimum": _round(min(pairs)),
            # Guards the stored centroid against drifting away from its members.
            "centroid_vs_member_mean": _round(
                float(_vector(centroid, dimensions) @ (mean / np.linalg.norm(mean)))),
        })
    report.sort(key=lambda item: item["pairwise_cosine_median"])
    return report


def _separation(conn, galleries: list[tuple], limit: int = 5,
                alias_threshold: float = 0.70) -> dict:
    """Strongest centroid similarity between two different performers."""
    centroids = []
    for _performer_id, name, centroid, dimensions in galleries:
        vector = _vector(centroid, dimensions)
        norm = float(np.linalg.norm(vector))
        if not np.isfinite(norm) or norm <= 0.0:
            continue
        centroids.append((vector / norm, name))
    if len(centroids) < 2:
        return {"maximum": None, "top_pairs": [], "above_intra_gallery_threshold": 0,
                "alias_threshold": alias_threshold, "above_alias_threshold": 0,
                "alias_pairs": [], "pairs_by_threshold": {}}
    # Centroids are stored as unit vectors; normalising here keeps the report a
    # cosine even if a future build ever stores them otherwise.
    matrix = np.asarray([item[0] for item in centroids], dtype=np.float32)
    similarities = matrix @ matrix.T
    np.fill_diagonal(similarities, -1.0)
    pairs = []
    for left in range(len(centroids)):
        for right in range(left + 1, len(centroids)):
            pairs.append((float(similarities[left, right]),
                          centroids[left][1], centroids[right][1]))
    pairs.sort(reverse=True)
    # Two performers whose centroids score like two photos of one face are either an
    # alias of the same person or one profile carrying somebody else's pictures; both
    # need a human. The 0.50 count is lookalike noise, not the same question, so the
    # two thresholds are reported apart instead of as one number.
    return {
        "maximum": _round(pairs[0][0]),
        "top_pairs": [{"cosine": _round(score), "performers": [first, second]}
                      for score, first, second in pairs[:limit]],
        "above_intra_gallery_threshold": sum(1 for score, _first, _second in pairs
                                            if score >= 0.5),
        "alias_threshold": alias_threshold,
        "above_alias_threshold": sum(1 for score, _first, _second in pairs
                                     if score >= alias_threshold),
        "alias_pairs": [{"cosine": _round(score), "performers": [first, second]}
                        for score, first, second in pairs if score >= alias_threshold],
        "pairs_by_threshold": {str(step): sum(1 for score, _first, _second in pairs
                                             if score >= step)
                               for step in (0.5, 0.6, 0.7, 0.8)},
    }


def _source_mix(conn) -> list[dict]:
    """How many accepted references each provider contributed on its own."""
    rows = conn.execute("""
        SELECT single_source.source, count(*) AS accepted
        FROM performer_reference_embeddings AS e
        JOIN (
            SELECT performer_id, content_sha256, min(source) AS source
            FROM performer_reference_images
            WHERE active=TRUE AND content_sha256 IS NOT NULL
            GROUP BY performer_id, content_sha256
            HAVING count(DISTINCT source) = 1
        ) AS single_source
          ON single_source.performer_id = e.performer_id
         AND single_source.content_sha256 = e.content_sha256
        GROUP BY single_source.source
        ORDER BY accepted DESC
    """).fetchall()
    return [{"source": str(row[0]), "accepted_references": int(row[1])} for row in rows]


def _coverage(conn) -> dict:
    """How much of the catalogue the galleries actually cover.

    A gallery row exists only for a profile somebody chose to build, so this is
    the number that says whether the matcher can help at all - not the status
    count, which is about the profiles that were built.
    """
    row = conn.execute("""
        SELECT (SELECT count(*) FROM performer_catalog WHERE active),
               (SELECT count(DISTINCT performer_id) FROM performer_reference_images
                 WHERE active),
               (SELECT count(*) FROM performer_reference_galleries),
               (SELECT count(*) FROM performer_reference_galleries WHERE status='ready')
    """).fetchone()
    catalog, with_images, built, ready = (int(value or 0) for value in row)
    return {
        "catalog_performers": catalog,
        "performers_with_reference_images": with_images,
        "built_galleries": built,
        "ready_galleries": ready,
        "share_of_catalog_with_a_vector": _round(ready / catalog if catalog else None),
        "share_of_profiles_with_images_built": _round(built / with_images if with_images else None),
    }


def _reference_images(conn) -> dict:
    """The provider material, and how much of it has ever been looked at."""
    rows = conn.execute("""
        SELECT source,
               count(*) AS active,
               count(*) FILTER (WHERE processed_at IS NOT NULL) AS processed,
               count(*) FILTER (WHERE processed_at IS NOT NULL AND face_count = 0) AS no_face,
               count(*) FILTER (WHERE processed_at IS NOT NULL AND face_count > 1) AS many_faces,
               count(*) FILTER (WHERE local_path IS NOT NULL) AS stored_locally
        FROM performer_reference_images WHERE active
        GROUP BY source ORDER BY active DESC
    """).fetchall()
    by_source = [{"source": str(row[0]), "active": int(row[1]), "processed": int(row[2]),
                  "without_a_face": int(row[3]), "with_several_faces": int(row[4]),
                  "stored_locally": int(row[5])} for row in rows]
    active = sum(item["active"] for item in by_source)
    processed = sum(item["processed"] for item in by_source)
    return {"by_source": by_source, "active": active, "processed": processed,
            "share_processed": _round(processed / active if active else None)}


def _duplicate_names(conn, limit: int = 5) -> dict:
    """The same name under two providers - a decision for a person, not a merge.

    Short names collide honestly ("Romeo" is many people), so this counts the
    candidates and shows the worst ones; only the embedding separation above
    argues that two profiles are one person.
    """
    shared = conn.execute("""
        SELECT count(*) FROM (
            SELECT lower(name) FROM performer_catalog WHERE active GROUP BY 1
            HAVING count(DISTINCT split_part(id, ':', 1)) > 1) AS shared
    """).fetchone()[0]
    examples = conn.execute("""
        SELECT lower(name), count(*) AS ids, count(DISTINCT split_part(id, ':', 1)) AS sources
        FROM performer_catalog c
        WHERE active AND lower(name) IN (
            SELECT lower(name) FROM performer_catalog WHERE active GROUP BY 1
            HAVING count(DISTINCT split_part(id, ':', 1)) > 1)
        GROUP BY 1 ORDER BY ids DESC, 1 LIMIT %s
    """, (max(1, int(limit)),)).fetchall()
    return {"names_under_two_providers": int(shared),
            "worst_collisions": [{"name": str(row[0]), "catalog_ids": int(row[1]),
                                  "providers": int(row[2])} for row in examples]}


def _abstentions(conn) -> list[dict]:
    rows = conn.execute("""
        SELECT CASE WHEN single_face_count < 3 THEN 'too_few_single_face_images'
                    ELSE 'consensus_without_a_dominant_cluster' END AS reason,
               count(*) AS profiles,
               min(reference_image_count) AS fewest_images,
               max(reference_image_count) AS most_images
        FROM performer_reference_galleries
        WHERE status = 'no_vector'
        GROUP BY 1
        ORDER BY profiles DESC
    """).fetchall()
    return [{"reason": str(row[0]), "profiles": int(row[1]),
             "images_range": [int(row[2]), int(row[3])]} for row in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top-pairs", type=int, default=5)
    parser.add_argument("--alias-threshold", type=float, default=0.70,
                        help="Centroid cosine that suggests one person under two profiles")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        statuses = conn.execute(
            "SELECT status, count(*) FROM performer_reference_galleries "
            "GROUP BY status ORDER BY status").fetchall()
        faces = conn.execute(
            "SELECT face_count, count(*) FROM performer_reference_images "
            "WHERE processed_at IS NOT NULL GROUP BY face_count ORDER BY face_count").fetchall()
        galleries = conn.execute("""
            SELECT performer_id, model_version, centroid, embedding_dimensions, name
            FROM performer_reference_galleries AS g
            JOIN performer_catalog AS c ON c.id = g.performer_id
            WHERE g.status = 'ready'
        """).fetchall()
        accepted = conn.execute(
            "SELECT count(*) FROM performer_reference_embeddings").fetchone()[0]
        model_versions = {str(row[1]) for row in galleries}
        ready = [(row[0], row[4], row[2], row[3]) for row in galleries]

        print(json.dumps({
            "ok": True,
            "galleries_by_status": {str(name): int(count) for name, count in statuses},
            "ready_galleries": len(ready),
            "accepted_references": int(accepted),
            "model_versions": sorted(model_versions),
            "processed_images_by_face_count": {str(name): int(count) for name, count in faces},
            "weakest_galleries": _coherence(conn, ready)[:args.top_pairs],
            "centroid_separation": _separation(conn, ready, args.top_pairs,
                                               args.alias_threshold),
            "accepted_references_by_source": _source_mix(conn),
            "abstentions": _abstentions(conn),
            "coverage": _coverage(conn),
            "reference_images": _reference_images(conn),
            "duplicate_names": _duplicate_names(conn),
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
