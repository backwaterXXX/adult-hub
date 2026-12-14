"""Exploratory candidate confirmation across distinct scene frames."""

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

SCORE_FLOOR = 0.363
MARGIN_FLOOR = 0.05
DETECTOR_FLOOR = 0.90
SUPPORT = (1, 2, 3)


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


def summarize(scenes, split, min_support):
    rows = [s for s in scenes if s["split"] == split]
    total = compatible = outside = scene_any = scene_hit = 0
    for s in rows:
        pred = {pid for pid, frames in s["support"].items() if len(frames) >= min_support}
        if pred:
            scene_any += 1
            good = pred & s["cast"]
            bad = pred - s["cast"]
            compatible += len(good)
            outside += len(bad)
            total += len(pred)
            scene_hit += int(bool(good))
    return {
        "scenes": len(rows),
        "unique_scene_profile_candidates": total,
        "compatible_candidates": compatible,
        "outside_cast_candidates": outside,
        "candidate_precision": ratio(compatible, total),
        "scenes_with_candidate": scene_any,
        "scenes_with_compatible_candidate": scene_hit,
        "compatible_scene_rate": ratio(scene_hit, scene_any),
        "scene_coverage": ratio(scene_any, len(rows)),
    }


def benchmark(archive):  # noqa: C901 - sequential measurement and report
    try:
        os.nice(10)
    except OSError:
        pass
    t0 = time.perf_counter()
    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    with tempfile.TemporaryDirectory(prefix="adult-hub-biometric-repeat-", dir="/tmp") as td:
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
        total_faces = 0
        face_matches = 0
        frames_with_face = 0
        frame_count = 0
        for row in manifest["scenes"]:
            scene = {
                "ordinal": int(row["ordinal"]),
                "split": row["split"],
                "cast": set(row["cast"]),
                "support": {},
                "frames": 0,
            }
            scenes.append(scene)
            for name in row["frames"]:
                scene["frames"] += 1
                frame_count += 1
                faces = extractor.extract((root / name).read_bytes())
                if faces:
                    frames_with_face += 1
                frame_candidates = set()
                for face in faces:
                    total_faces += 1
                    if face.detector_score < DETECTOR_FLOOR:
                        continue
                    scores = matrix @ np.asarray(face.embedding, dtype=np.float32)
                    profile = np.full(manifest["gallery_count"], -np.inf, dtype=np.float32)
                    np.maximum.at(profile, ids - 1, scores)
                    order = np.argpartition(profile, -2)[-2:]
                    order = order[np.argsort(profile[order])[::-1]]
                    best = float(profile[order[0]])
                    second = float(profile[order[1]])
                    margin = best - second
                    if best < SCORE_FLOOR or margin < MARGIN_FLOOR or abs(margin) <= 1e-6:
                        continue
                    candidate = int(order[0] + 1)
                    frame_candidates.add(candidate)
                    face_matches += 1
                for candidate in frame_candidates:
                    scene["support"].setdefault(candidate, set()).add(name)
        results = {
            s: {str(n): summarize(scenes, s, n) for n in SUPPORT}
            for s in ("development", "holdout")
        }
        return {
            "ok": True,
            "gallery_profiles": manifest["gallery_count"],
            "gallery_images": len(gallery),
            "scene_groups_by_split": {
                s: sum(r["split"] == s for r in scenes) for s in ("development", "holdout")
            },
            "scene_frames": frame_count,
            "frames_with_face": frames_with_face,
            "detected_faces": total_faces,
            "face_matches_before_repeat_filter": face_matches,
            "operating_point": {
                "cosine": SCORE_FLOOR,
                "margin": MARGIN_FLOOR,
                "min_detector_score": DETECTOR_FLOOR,
            },
            "repeat_support_results": results,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "interpretation": "candidate support across frames; scene credits do not label each face; small pilot",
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
