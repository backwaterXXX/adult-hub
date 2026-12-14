"""Automatic face-quality, similarity, and margin sweep on exact-scene labels."""

from __future__ import annotations
import argparse
import itertools
import json
import os
import resource
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
import numpy as np
from resolver.biometric_faces import FaceExtractor

SCORES = (0.363, 0.45, 0.50, 0.55)
MARGINS = (0.0, 0.05, 0.10)
MIN_SIDES = (0, 40, 60, 80, 100)
DETECTOR_FLOORS = (0.8, 0.9, 0.95)
PRECISION_GATE = 0.90
MIN_MATCHES = 24


def unpack_safely(archive, destination):
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            rel = PurePosixPath(member.name)
            if rel.is_absolute() or ".." in rel.parts or not member.isfile():
                continue
            out = destination.joinpath(*rel.parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                continue
            with src, out.open("wb") as dst:
                while True:
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    dst.write(block)
    return json.loads((destination / "manifest.json").read_text())


def ratio(a, b):
    return round(a / b, 4) if b else None


def evaluate(scenes, split, score_floor, margin_floor, min_side, detector_floor):
    rows = [s for s in scenes if s["split"] == split]
    records = [r for s in rows for r in s["faces"]]
    selected = [
        r
        for r in records
        if r["score"] >= score_floor
        and r["margin"] >= margin_floor
        and r["min_side"] >= min_side
        and r["detector"] >= detector_floor
        and not r["tie"]
    ]
    cand = {s["ordinal"]: set() for s in rows}
    for r in selected:
        cand[r["scene"]].add(r["candidate"])
    compatible = sum(int(r["correct"]) for r in selected)
    outside = len(selected) - compatible
    pair_ok = pair_out = scenes_with_candidate = scenes_with_cast_match = 0
    for s in rows:
        pred = cand[s["ordinal"]]
        if pred:
            scenes_with_candidate += 1
            good = pred & s["cast"]
            bad = pred - s["cast"]
            pair_ok += len(good)
            pair_out += len(bad)
            scenes_with_cast_match += int(bool(good))
    total_pairs = pair_ok + pair_out
    return {
        "threshold": score_floor,
        "margin": margin_floor,
        "min_face_side_px": min_side,
        "min_detector_score": detector_floor,
        "faces_detected_before_filter": len(records),
        "faces_matched": len(selected),
        "face_compatible": compatible,
        "face_outside_cast": outside,
        "face_precision": ratio(compatible, len(selected)),
        "face_coverage": ratio(len(selected), len(records)),
        "unique_scene_candidates": total_pairs,
        "scene_candidate_compatible": pair_ok,
        "scene_candidate_outside_cast": pair_out,
        "scene_candidate_precision": ratio(pair_ok, total_pairs),
        "scenes": len(rows),
        "scenes_with_candidate": scenes_with_candidate,
        "scenes_with_compatible_candidate": scenes_with_cast_match,
    }


def benchmark(archive):
    try:
        os.nice(10)
    except OSError:
        pass
    t0 = time.perf_counter()
    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    with tempfile.TemporaryDirectory(prefix="adult-hub-biometric-quality-", dir="/tmp") as td:
        root = Path(td)
        manifest = unpack_safely(archive, root)
        gallery = sorted((root / "gallery").glob("*.img"))
        vectors = []
        identities = []
        for path in gallery:
            faces = extractor.extract(path.read_bytes())
            if faces:
                vectors.append(faces[0].embedding)
                identities.append(int(path.stem.split("_")[0]))
        matrix = np.asarray(vectors, dtype=np.float32)
        ids = np.asarray(identities, dtype=np.int32)
        scenes = []
        errors = 0
        side_dist = {}
        detector_dist = {}
        for row in manifest["scenes"]:
            scene = {
                "ordinal": int(row["ordinal"]),
                "split": row["split"],
                "cast": set(row["cast"]),
                "faces": [],
            }
            scenes.append(scene)
            for name in row["frames"]:
                try:
                    faces = extractor.extract((root / name).read_bytes())
                except Exception:
                    errors += 1
                    continue
                for face in faces:
                    box = face.box_xywh
                    min_side = min(int(box[2]), int(box[3]))
                    detector = float(face.detector_score)
                    side_dist[str(min_side)] = side_dist.get(str(min_side), 0) + 1
                    key = str(round(detector, 2))
                    detector_dist[key] = detector_dist.get(key, 0) + 1
                    scores = matrix @ np.asarray(face.embedding, dtype=np.float32)
                    profile = np.full(manifest["gallery_count"], -np.inf, dtype=np.float32)
                    np.maximum.at(profile, ids - 1, scores)
                    order = np.argpartition(profile, -2)[-2:]
                    order = order[np.argsort(profile[order])[::-1]]
                    best = float(profile[order[0]])
                    second = float(profile[order[1]])
                    candidate = int(order[0] + 1)
                    scene["faces"].append(
                        {
                            "scene": scene["ordinal"],
                            "candidate": candidate,
                            "score": best,
                            "margin": best - second,
                            "min_side": min_side,
                            "detector": detector,
                            "correct": candidate in scene["cast"],
                            "tie": abs(best - second) <= 1e-6,
                        }
                    )
        combos = [
            evaluate(scenes, s, *c)
            for s in ("development", "holdout")
            for c in itertools.product(SCORES, MARGINS, MIN_SIDES, DETECTOR_FLOORS)
        ]
        development = [
            x
            for x in combos
            if x["faces_detected_before_filter"] >= 0
            and x["scenes"] == sum(r["split"] == "development" for r in scenes)
        ]
        candidates = [
            x
            for x in development
            if x["faces_matched"] >= MIN_MATCHES
            and x["face_precision"] is not None
            and x["face_precision"] >= PRECISION_GATE
        ]
        selected = (
            max(candidates, key=lambda x: (x["faces_matched"], x["face_precision"]))
            if candidates
            else None
        )
        best_precision = max(
            (x for x in development if x["faces_matched"] >= MIN_MATCHES),
            key=lambda x: (x["face_precision"] or 0, x["faces_matched"]),
            default=None,
        )
        selected_holdout = None
        if selected:
            selected_holdout = evaluate(
                scenes,
                "holdout",
                selected["threshold"],
                selected["margin"],
                selected["min_face_side_px"],
                selected["min_detector_score"],
            )
        return {
            "ok": True,
            "gallery_profiles": manifest["gallery_count"],
            "gallery_images": len(gallery),
            "gallery_profiles_with_face": len(set(identities)),
            "scene_groups": len(scenes),
            "scene_groups_by_split": {
                s: sum(r["split"] == s for r in scenes) for s in ("development", "holdout")
            },
            "detected_query_faces": sum(len(s["faces"]) for s in scenes),
            "query_face_size_bins": side_dist,
            "query_detector_score_bins": detector_dist,
            "provisional_dev_gate": {"precision": PRECISION_GATE, "minimum_matches": MIN_MATCHES},
            "selected_development_operating_point": selected,
            "selected_operating_point_holdout": selected_holdout,
            "best_development_precision_with_minimum_matches": best_precision,
            "development_operating_points_meeting_gate": len(candidates),
            "parameter_grid_count_per_split": len(development),
            "frame_extraction_errors": errors,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "interpretation": "scene-cast compatibility proxy; threshold gate is exploratory, not user-approved",
        }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--archive", type=Path, required=True)
    a = p.parse_args()
    try:
        print(json.dumps(benchmark(a.archive), sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}, sort_keys=True))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
