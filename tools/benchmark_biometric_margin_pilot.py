"""Automatic score-margin abstention analysis on the local multi-frame pilot."""

from __future__ import annotations
import argparse
import json
import os
import resource
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
import numpy as np
from resolver.biometric_faces import FaceExtractor

SCORES = (0.363, 0.45, 0.50, 0.55, 0.60, 0.65)
MARGINS = (0.0, 0.02, 0.05, 0.10)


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


def summarize(scenes, split, score_floor, margin_floor):
    rows = [s for s in scenes if s["split"] == split]
    records = [r for s in rows for r in s["faces"]]
    selected = [
        r
        for r in records
        if r["score"] >= score_floor and r["margin"] >= margin_floor and not r["tie"]
    ]
    candidate_by_scene = {s["ordinal"]: set() for s in rows}
    for r in selected:
        candidate_by_scene[r["scene"]].add(r["candidate"])
    compatible = sum(int(r["correct"]) for r in selected)
    outside = len(selected) - compatible
    pair_ok = pair_out = scene_any = scene_hit = 0
    for s in rows:
        pred = candidate_by_scene[s["ordinal"]]
        if pred:
            scene_any += 1
            good = pred & s["cast"]
            bad = pred - s["cast"]
            pair_ok += len(good)
            pair_out += len(bad)
            scene_hit += int(bool(good))
    total_pairs = pair_ok + pair_out
    return {
        "faces_detected": len(records),
        "faces_matched": len(selected),
        "face_compatible": compatible,
        "face_outside_cast": outside,
        "face_precision": ratio(compatible, len(selected)),
        "face_coverage": ratio(len(selected), len(records)),
        "scenes": len(rows),
        "scenes_with_candidate": scene_any,
        "scenes_with_compatible_candidate": scene_hit,
        "unique_scene_candidates": total_pairs,
        "scene_candidate_compatible": pair_ok,
        "scene_candidate_outside_cast": pair_out,
        "scene_candidate_precision": ratio(pair_ok, total_pairs),
    }


def benchmark(archive):
    try:
        os.nice(10)
    except OSError:
        pass
    t0 = time.perf_counter()
    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    with tempfile.TemporaryDirectory(prefix="adult-hub-biometric-margin-", dir="/tmp") as td:
        root = Path(td)
        manifest = unpack_safely(archive, root)
        gallery = sorted((root / "gallery").glob("*.img"))
        vectors = []
        identities = []
        gallery_no_face = gallery_multi = 0
        for path in gallery:
            faces = extractor.extract(path.read_bytes())
            if faces:
                gallery_multi += int(len(faces) > 1)
                vectors.append(faces[0].embedding)
                identities.append(int(path.stem.split("_")[0]))
            else:
                gallery_no_face += 1
        matrix = np.asarray(vectors, dtype=np.float32)
        ids = np.asarray(identities, dtype=np.int32)
        scenes = []
        for row in manifest["scenes"]:
            scene = {
                "ordinal": int(row["ordinal"]),
                "split": row["split"],
                "cast": set(row["cast"]),
                "faces": [],
            }
            scenes.append(scene)
            for name in row["frames"]:
                faces = extractor.extract((root / name).read_bytes())
                for face in faces:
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
                            "correct": candidate in scene["cast"],
                            "tie": abs(best - second) <= 1e-6,
                        }
                    )
        results = {
            s: {
                f"{score:.3f}/{margin:.2f}": summarize(scenes, s, score, margin)
                for score in SCORES
                for margin in MARGINS
            }
            for s in ("development", "holdout")
        }
        return {
            "ok": True,
            "gallery_profiles": manifest["gallery_count"],
            "gallery_images": len(gallery),
            "gallery_images_without_face": gallery_no_face,
            "gallery_multiple_face_images": gallery_multi,
            "scene_groups": len(scenes),
            "scene_groups_by_split": {
                s: sum(r["split"] == s for r in scenes) for s in ("development", "holdout")
            },
            "results": results,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "interpretation": "scene-cast compatibility proxy; small pilot, not a validation set",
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
