#!/usr/bin/env python3
"""Measure the gallery decision layer against the stored reference photos.

Usage:
    python3 tools/benchmark_gallery_decision_layer.py --limit 500 --sweep

Every accepted reference photo is treated as a single frame of a video whose
performer is known, and the decision layer from
``common/performer_gallery_matching.py`` has to say who it is. The photo's own
contribution is removed from its gallery first (leave-one-out), otherwise the
photo would be compared with a centroid built from itself. Support from several
moments cannot be measured on stills, so the support rule is relaxed to one
frame; everything else uses the production settings.

The tool only reads PostgreSQL. It reports aggregate numbers: how often the
right performer ranks first, how wide the margin is, how the decisions split
between ``auto``, ``candidate`` and ``no_result``, and how that split moves when
the threshold or the margin changes. No vectors, image bytes or source URLs are
printed.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.performer_gallery_matching import (  # noqa: E402
    AUTO,
    FrameObservation,
    MatchSettings,
    decide,
)
from common.performer_lookalikes import unit  # noqa: E402
from common.performer_gallery_index import (  # noqa: E402
    load_gallery_photos,
    load_ready_galleries,
    lookalike_exclusions,
)


def sample_photos(photos: dict[str, np.ndarray], limit: int) -> list[tuple[str, int]]:
    """Spread the sample across performers; keep whole small galleries."""
    total = sum(len(vectors) for vectors in photos.values())
    order = sorted(photos)
    if total <= limit:
        return [(performer_id, index) for performer_id in order
                for index in range(len(photos[performer_id]))]
    quota = max(1, math.ceil(limit / len(order)))
    sample = []
    for performer_id in order:
        count = len(photos[performer_id])
        if count <= quota:
            picked = range(count)
        else:
            step = count / quota
            picked = sorted({int(index * step) for index in range(quota)})
        for index in picked:
            sample.append((performer_id, index))
            if len(sample) >= limit:
                return sample
    return sample


def leave_one_out(vectors: np.ndarray, index: int) -> np.ndarray | None:
    """Centroid of the gallery without this photo, or None for a single photo."""
    if len(vectors) < 2:
        return None
    return unit(vectors.sum(axis=0) - vectors[index])


def _summary(values: list[float]) -> dict:
    if not values:
        return {}
    array = np.asarray(values, dtype=np.float32)
    return {name: round(float(np.quantile(array, quantile)), 4)
            for name, quantile in (("p10", 0.10), ("p50", 0.50),
                                   ("p90", 0.90), ("min", 0.0), ("max", 1.0))}


def evaluate(conn, *, limit: int, settings: MatchSettings) -> dict:
    galleries = load_ready_galleries(conn)
    if len(galleries) < 2:
        return {"ok": False, "error_type": "TooFewReadyGalleries"}
    performer_ids = [row[0] for row in galleries]
    centroids = np.asarray([row[2] for row in galleries], dtype=np.float32)
    stored = {row[0]: tuple(float(value) for value in row[2]) for row in galleries}
    photos = load_gallery_photos(conn, performer_ids)
    excluded = lookalike_exclusions(performer_ids, centroids, photos)

    levels: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    correct: Counter[str] = Counter()
    scores: list[float] = []
    margins: list[float] = []
    judged = 0

    for performer_id, index in sample_photos(photos, limit):
        vectors = photos[performer_id]
        centroid = leave_one_out(vectors, index)
        if centroid is None:
            continue
        galleries_for_frame = dict(stored)
        galleries_for_frame[performer_id] = tuple(float(value) for value in centroid)
        result = decide(
            [FrameObservation(timestamp=0.0,
                              embedding=tuple(float(value) for value in vectors[index]),
                              detector_score=1.0, box_min_side=0)],
            galleries_for_frame,
            settings=MatchSettings(threshold=settings.threshold, margin=settings.margin,
                                   minimum_support_frames=1, minimum_face_side=0),
            excluded_performers=excluded)
        judged += 1
        levels[result["level"]] += 1
        reasons[result["reason"]] += 1
        ranked_first = result["performer_id"] or result.get("closest_performer_id")
        if ranked_first == performer_id:
            correct[result["level"]] += 1
        if result["score"] is not None:
            scores.append(result["score"])
        if result["margin"] is not None:
            margins.append(result["margin"])

    return {
        "ok": True,
        "ready_galleries": len(galleries),
        "photos_stored": int(sum(len(vectors) for vectors in photos.values())),
        "photos_judged": judged,
        "threshold": settings.threshold,
        "margin": settings.margin,
        "performers_in_lookalike_groups": len(excluded),
        "levels": dict(sorted(levels.items())),
        "reasons": dict(sorted(reasons.items())),
        "top1_accuracy": round(sum(correct.values()) / judged, 4) if judged else None,
        "top1_accuracy_by_level": {level: round(correct[level] / levels[level], 4)
                                   for level in sorted(levels)},
        "score_quantiles": _summary(scores),
        "margin_quantiles": _summary(margins),
    }


def sweep(conn, *, limit: int, settings: MatchSettings) -> list[dict]:
    variants = [MatchSettings(threshold=threshold, margin=settings.margin)
                for threshold in (0.55, 0.60, 0.65)]
    variants += [MatchSettings(threshold=settings.threshold, margin=margin)
                 for margin in (0.05, 0.10, 0.15)]
    rows = []
    for variant in variants:
        report = evaluate(conn, limit=limit, settings=variant)
        if not report.get("ok"):
            return [report]
        rows.append({
            "threshold": variant.threshold,
            "margin": variant.margin,
            "levels": report["levels"],
            "top1_accuracy": report["top1_accuracy"],
            "auto_share": round(report["levels"].get(AUTO, 0) / report["photos_judged"], 4),
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=500,
                        help="How many reference photos to judge")
    parser.add_argument("--threshold", type=float, default=0.60)
    parser.add_argument("--margin", type=float, default=0.10)
    parser.add_argument("--sweep", action="store_true",
                        help="Repeat with neighbouring thresholds and margins")
    args = parser.parse_args(argv)

    settings = MatchSettings(threshold=args.threshold, margin=args.margin)
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        report = evaluate(conn, limit=args.limit, settings=settings)
        if args.sweep and report.get("ok"):
            report["sweep"] = sweep(conn, limit=args.limit, settings=settings)
        print(json.dumps(report, sort_keys=True))
        return 0 if report.get("ok") else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
