"""Exploratory local SFace benchmark over stored and sampled scene frames."""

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

THRESHOLDS = (0.363, 0.50, 0.55, 0.60)


def unpack_safely(archive, destination):
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            rel = PurePosixPath(member.name)
            if rel.is_absolute() or ".." in rel.parts or not member.isfile():
                continue
            out = destination.joinpath(*rel.parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                continue
            with source, out.open("wb") as target:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    target.write(block)
    return json.loads((destination / "manifest.json").read_text())


def ratio(a, b):
    return round(a / b, 4) if b else None


def summarize(scene_records, split, threshold, source_filter):
    rows = [s for s in scene_records if s["split"] == split]
    recs = [
        r
        for s in rows
        for r in s["faces"]
        if source_filter == "all" or r["source"] == source_filter
    ]
    detected = len(recs)
    matched = compatible = outside = ambiguous = 0
    candidates = {s["ordinal"]: set() for s in rows}
    for r in recs:
        if r["score"] < threshold:
            continue
        if r["tie"]:
            ambiguous += 1
            continue
        matched += 1
        compatible += int(r["correct"])
        outside += int(not r["correct"])
        candidates[r["scene"]].add(r["candidate"])
    candidate_total = pair_ok = pair_outside = 0
    scenes_with_candidate = scenes_with_cast_match = 0
    scenes_with_face = sum(
        bool([r for r in s["faces"] if source_filter == "all" or r["source"] == source_filter])
        for s in rows
    )
    for s in rows:
        pred = candidates[s["ordinal"]]
        if pred:
            scenes_with_candidate += 1
            good = pred.intersection(s["cast"])
            bad = pred.difference(s["cast"])
            pair_ok += len(good)
            pair_outside += len(bad)
            candidate_total += len(pred)
            scenes_with_cast_match += int(bool(good))
    return {
        "scenes": len(rows),
        "scenes_with_face": scenes_with_face,
        "detected_faces": detected,
        "face_matches": matched,
        "face_cast_compatible": compatible,
        "face_outside_cast": outside,
        "face_compatibility_precision": ratio(compatible, matched),
        "face_match_coverage": ratio(matched, detected),
        "ambiguous_faces": ambiguous,
        "scenes_with_candidate": scenes_with_candidate,
        "scene_candidate_coverage": ratio(scenes_with_candidate, len(rows)),
        "unique_scene_candidates": candidate_total,
        "scene_candidate_compatible": pair_ok,
        "scene_candidate_outside_cast": pair_outside,
        "scene_candidate_precision": ratio(pair_ok, candidate_total),
        "scenes_with_cast_compatible_candidate": scenes_with_cast_match,
        "compatible_scene_rate": ratio(scenes_with_cast_match, scenes_with_candidate),
    }


def benchmark(archive):  # noqa: C901 - sequential measurement and report
    try:
        os.nice(10)
    except OSError:
        pass
    started = time.perf_counter()
    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    with tempfile.TemporaryDirectory(prefix="adult-hub-biometric-multiframe-", dir="/tmp") as td:
        root = Path(td)
        manifest = unpack_safely(archive, root)
        gallery = sorted((root / "gallery").glob("*.img"))
        vectors = []
        identities = []
        no_face = multi = errors = 0
        for i, path in enumerate(gallery, 1):
            try:
                faces = extractor.extract(path.read_bytes())
                if not faces:
                    no_face += 1
                else:
                    multi += int(len(faces) > 1)
                    vectors.append(faces[0].embedding)
                    identities.append(int(path.stem.split("_")[0]))
            except Exception:
                errors += 1
            if i % 1000 == 0:
                print(
                    json.dumps({"phase": "gallery", "processed": i, "total": len(gallery)}),
                    flush=True,
                )
        matrix = np.asarray(vectors, dtype=np.float32)
        ids = np.asarray(identities, dtype=np.int32)
        scenes = []
        frame_stats = {
            s: {
                k: {"frames": 0, "with_face": 0, "without_face": 0, "multi_face": 0, "faces": 0}
                for k in ("stored", "sampled")
            }
            for s in ("development", "holdout")
        }
        scene_errors = 0
        for row in manifest["scenes"]:
            scene = {
                "ordinal": int(row["ordinal"]),
                "split": row["split"],
                "cast": set(row["cast"]),
                "faces": [],
            }
            scenes.append(scene)
            for filename in row["frames"]:
                source = "stored" if filename.endswith("/stored.img") else "sampled"
                stats = frame_stats[row["split"]][source]
                stats["frames"] += 1
                try:
                    faces = extractor.extract((root / filename).read_bytes())
                except Exception:
                    scene_errors += 1
                    continue
                if not faces:
                    stats["without_face"] += 1
                    continue
                stats["with_face"] += 1
                stats["multi_face"] += int(len(faces) > 1)
                stats["faces"] += len(faces)
                for face in faces:
                    scores = matrix @ np.asarray(face.embedding, dtype=np.float32)
                    profile_scores = np.full(manifest["gallery_count"], -np.inf, dtype=np.float32)
                    np.maximum.at(profile_scores, ids - 1, scores)
                    n = min(2, len(profile_scores))
                    order = np.argpartition(profile_scores, -n)[-n:]
                    order = order[np.argsort(profile_scores[order])[::-1]]
                    candidate = int(order[0] + 1)
                    score = float(profile_scores[order[0]])
                    tie = n > 1 and abs(score - float(profile_scores[order[1]])) <= 1e-6
                    scene["faces"].append(
                        {
                            "scene": scene["ordinal"],
                            "source": source,
                            "score": score,
                            "candidate": candidate,
                            "correct": candidate in scene["cast"],
                            "tie": tie,
                        }
                    )
        result = {}
        for split in ("development", "holdout"):
            result[split] = {}
            for source in ("stored", "sampled", "all"):
                result[split][source] = {
                    str(t): summarize(scenes, split, t, source) for t in THRESHOLDS
                }
        return {
            "model_sha256": {
                "detector": os.environ.get("FACE_DETECTOR_SHA256", ""),
                "recognizer": os.environ.get("FACE_RECOGNIZER_SHA256", ""),
            },
            "thresholds": result,
            "gallery_profiles": manifest["gallery_count"],
            "gallery_images": len(gallery),
            "gallery_profiles_with_face": len(set(identities)),
            "gallery_images_without_face": no_face,
            "gallery_multiple_face_images": multi,
            "gallery_failures": errors,
            "scene_groups": len(scenes),
            "scene_groups_by_split": {
                s: sum(r["split"] == s for r in scenes) for s in ("development", "holdout")
            },
            "frame_detection": frame_stats,
            "scene_frame_failures": scene_errors,
            "elapsed_seconds": round(time.perf_counter() - started, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "interpretation": "scene-cast compatibility proxy; credits do not label each visible face; pilot is exploratory",
        }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--archive", type=Path, required=True)
    a = p.parse_args()
    try:
        print(json.dumps({"ok": True, **benchmark(a.archive)}, sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}, sort_keys=True))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
