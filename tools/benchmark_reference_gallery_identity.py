#!/usr/bin/env python3
"""Measure gallery identity decisions on local pHash thumbnails.

Usage:
    python3 tools/benchmark_reference_gallery_identity.py --limit 500

Every video with exactly one credited performer and a stored pHash thumbnail is
a labelled sample: the thumbnail should resolve to that performer's gallery and
to nobody else. Videos whose performer has no ready gallery are negative
samples, so a claim there counts as a false positive.

The thumbnail is one frame chosen by the existing pHash pipeline, not an
arbitrary scene face, so the result describes recognition on that frame and
does not by itself justify automatic cast assignment.

The tool only reads PostgreSQL. It prints similarity statistics and decision
counts; no vectors, image bytes or source URLs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from resolver.biometric_faces import FaceExtractor  # noqa: E402

THRESHOLDS = (0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
MARGINS = (0.0, 0.02, 0.05, 0.10, 0.15)


def split_for(performer_id: str) -> str:
    """Deterministic development/holdout split by performer, never by video."""
    digest = hashlib.sha256(("split:" + performer_id).encode("utf-8")).hexdigest()
    return "development" if int(digest[:2], 16) % 100 < 70 else "holdout"


def _vector(blob: bytes, dimensions: int) -> np.ndarray:
    vector = np.frombuffer(blob, dtype="<f4").astype(np.float32).reshape(dimensions)
    return vector / np.linalg.norm(vector)


def summarize(records: list[dict], thresholds=THRESHOLDS, margins=MARGINS) -> dict:
    """Turn per-thumbnail top scores into decision counts per operating point.

    A record is claimed when the best gallery reaches ``threshold`` and beats
    the runner-up by ``margin``. A claim is correct only for a labelled record
    whose best gallery is the credited performer; a claim on a negative record
    is always wrong, which is how the tool prices guessing.
    """
    with_face = [record for record in records if record.get("faces", 0) > 0]
    splits = sorted({record.get("split", "development") for record in records})
    table = {}
    for split in splits:
        rows = []
        for threshold in thresholds:
            for margin in margins:
                claimed = [record for record in with_face
                           if record.get("split") == split
                           and record["top1"] >= threshold
                           and record["top1"] - record["top2"] >= margin]
                correct = [record for record in claimed
                           if record.get("labelled")
                           and record["top1_performer"] == record["performer_id"]]
                denominator = sum(1 for record in with_face if record.get("split") == split)
                rows.append({
                    "threshold": round(float(threshold), 4),
                    "margin": round(float(margin), 4),
                    "claimed": len(claimed),
                    "correct": len(correct),
                    "precision": round(len(correct) / len(claimed), 4) if claimed else None,
                    "coverage": round(len(claimed) / denominator, 4) if denominator else None,
                })
        table[split] = rows
    sides = sorted(record.get("face_min_side", 0) for record in with_face)
    size = {
        "median_px": sides[len(sides) // 2] if sides else None,
        "p90_px": sides[int(len(sides) * 0.9)] if sides else None,
        "share_at_least_64px": (round(sum(1 for side in sides if side >= 64) / len(sides), 4)
                                if sides else None),
        "share_at_least_96px": (round(sum(1 for side in sides if side >= 96) / len(sides), 4)
                                if sides else None),
    }
    labelled_with_face = {}
    for split in splits:
        labelled_with_face[split] = sum(
            1 for record in with_face
            if record.get("split") == split and record.get("labelled"))
    return {
        "videos": len(records),
        "face_size": size,
        "labelled_with_face_by_split": labelled_with_face,
        "videos_with_face": len(with_face),
        "videos_without_face": len(records) - len(with_face),
        "labelled_videos": sum(1 for record in records if record.get("labelled")),
        "negative_videos": sum(1 for record in records if not record.get("labelled")),
        "operating_points": table,
    }


def _sample_sql(limit: int) -> tuple[str, tuple]:
    """Single-cast videos with a thumbnail, mapped to at most one catalogue id."""
    sql = """
        WITH single_cast AS (
            SELECT video_id, min(performer_name) AS credited
            FROM video_performers
            GROUP BY video_id
            HAVING count(*) = 1
        ), labels AS (
            SELECT id AS performer_id, regexp_replace(
                public.unaccent('public.unaccent'::regdictionary, lower(name)),
                '[^[:alnum:]]', '', 'g') AS normalized
            FROM performer_catalog WHERE source='stashdb' AND active=TRUE
            UNION ALL
            SELECT a.performer_id, a.normalized
            FROM performer_catalog_aliases a
            JOIN performer_catalog c ON c.id = a.performer_id
            WHERE a.approved=TRUE AND a.origin='stashdb' AND c.active=TRUE
        ), unique_labels AS (
            SELECT normalized, min(performer_id) AS performer_id
            FROM labels WHERE normalized <> ''
            GROUP BY normalized HAVING count(DISTINCT performer_id) = 1
        )
        SELECT s.video_id, u.performer_id, t.image_bytes
        FROM single_cast s
        JOIN video_phash_thumbnails t ON t.video_id = s.video_id
        LEFT JOIN unique_labels u ON u.normalized = regexp_replace(
            public.unaccent('public.unaccent'::regdictionary, lower(s.credited)),
            '[^[:alnum:]]', '', 'g')
        ORDER BY s.video_id
        LIMIT %s
    """
    return sql, (max(1, int(limit)),)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=500, help="Maximum thumbnails to analyse")
    parser.add_argument("--pause-seconds", type=float, default=0.0)
    args = parser.parse_args(argv)

    if os.getenv("ADULT_HUB_BIOMETRIC_ENABLED", "false").strip().lower() != "true":
        print(json.dumps({"ok": False, "error_type": "BiometricDisabled"}, sort_keys=True))
        return 2

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    extractor = FaceExtractor()
    conn = db.connect(db_url)
    try:
        galleries = conn.execute(
            "SELECT performer_id, centroid, embedding_dimensions "
            "FROM performer_reference_galleries WHERE status='ready'").fetchall()
        ready = [(str(row[0]), _vector(row[1], row[2])) for row in galleries]
        if not ready:
            print(json.dumps({"ok": False, "error_type": "NoReadyGalleries"}, sort_keys=True))
            return 1
        gallery_ids = [performer_id for performer_id, _centroid in ready]
        gallery_id_set = set(gallery_ids)
        matrix = np.asarray([centroid for _performer_id, centroid in ready], dtype=np.float32)

        sql, params = _sample_sql(args.limit)
        samples = conn.execute(sql, params).fetchall()

        records = []
        for video_id, performer_id, image_bytes in samples:
            performer_id = str(performer_id) if performer_id else None
            faces = extractor.extract(bytes(image_bytes)) if image_bytes else ()
            record = {
                "video_id": str(video_id),
                "performer_id": performer_id,
                "split": split_for(performer_id or "unmapped"),
                "labelled": bool(performer_id) and performer_id in gallery_id_set,
                "faces": len(faces),
                "face_min_side": 0,
                "top1": -1.0,
                "top2": -1.0,
                "top1_performer": None,
            }
            if faces:
                # The most prominent face is the one a scene-level decision sees.
                face = max(faces, key=lambda item: item.box_xywh[2] * item.box_xywh[3])
                record["face_min_side"] = min(face.box_xywh[2], face.box_xywh[3])
                scores = matrix @ np.asarray(face.embedding, dtype=np.float32)
                order = np.argsort(scores)[::-1]
                record["top1"] = float(scores[order[0]])
                # A single gallery offers no runner-up, so the margin cannot
                # support a claim: mirror top1 instead of inventing separation.
                record["top2"] = (float(scores[order[1]]) if len(order) > 1
                                  else float(scores[order[0]]))
                record["top1_performer"] = gallery_ids[int(order[0])]
            records.append(record)
            if args.pause_seconds > 0:
                time.sleep(min(float(args.pause_seconds), 1.0))

        summary = summarize(records)
        best = None
        for split, rows in summary["operating_points"].items():
            for row in rows:
                if row["claimed"] >= 20 and row["precision"] is not None:
                    if best is None or row["precision"] > best["precision"]:
                        best = {**row, "split": split}
        print(json.dumps({
            "ok": True,
            "model_version": str(extractor.model_version),
            "gallery_profiles": len(ready),
            "sample": {"limit": args.limit, "videos": summary["videos"],
                       "with_face": summary["videos_with_face"],
                       "without_face": summary["videos_without_face"],
                       "labelled": summary["labelled_videos"],
                       "negatives": summary["negative_videos"],
                       "labelled_with_face": summary["labelled_with_face_by_split"],
                       "face_size": summary["face_size"]},
            "best_operating_point_at_20_claims": best,
            "operating_points": summary["operating_points"],
            "scope": "pHash thumbnail frame, not an arbitrary scene face",
        }, sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
