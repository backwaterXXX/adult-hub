"""Local, read-only SFace scene-cast compatibility benchmark."""

from __future__ import annotations
import argparse
import json
import math
import os
import resource
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
import numpy as np
from resolver.biometric_faces import FaceExtractor

THRESHOLDS = (0.363, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75)


def unpack_safely(archive: Path, destination: Path) -> dict:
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


def summarize(items, threshold):
    matched = compatible = outside = ambiguous = single_total = single_matched = single_ok = 0
    for score, correct, tie, single in items:
        single_total += int(single)
        if score < threshold:
            continue
        if tie:
            ambiguous += 1
            continue
        matched += 1
        compatible += int(correct)
        outside += int(not correct)
        if single:
            single_matched += 1
            single_ok += int(correct)

    def ratio(a, b):
        return round(a / b, 4) if b else None

    return {
        "detected_faces": len(items),
        "faces_with_match": matched,
        "ambiguous_matches": ambiguous,
        "cast_compatible_matches": compatible,
        "matches_outside_cast": outside,
        "match_coverage": ratio(matched, len(items)),
        "cast_compatibility_precision": ratio(compatible, matched),
        "single_cast_detected_faces": single_total,
        "single_cast_matches": single_matched,
        "single_cast_compatible": single_ok,
        "single_cast_precision": ratio(single_ok, single_matched),
    }


def benchmark(archive: Path) -> dict:  # noqa: C901 - sequential measurement and report
    try:
        os.nice(10)
    except OSError:
        pass
    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="adult-hub-biometric-scenes-", dir="/tmp") as td:
        root = Path(td)
        manifest = unpack_safely(archive, root)
        gallery_vectors = []
        gallery_ids = []
        gallery_no_face = gallery_multi = gallery_fail = 0
        gallery_files = sorted((root / "gallery").glob("*.img"))
        for i, path in enumerate(gallery_files, 1):
            try:
                faces = extractor.extract(path.read_bytes())
                if not faces:
                    gallery_no_face += 1
                else:
                    gallery_multi += int(len(faces) > 1)
                    gallery_vectors.append(faces[0].embedding)
                    gallery_ids.append(int(path.stem.split("_")[0]))
            except Exception:
                gallery_fail += 1
            if i % 1000 == 0:
                print(
                    json.dumps({"phase": "gallery", "processed": i, "total": len(gallery_files)}),
                    flush=True,
                )
        matrix = np.asarray(gallery_vectors, dtype=np.float32)
        id_vector = np.asarray(gallery_ids, dtype=np.int32)
        observations = {"holdout": [], "development": []}
        images = {
            "holdout": {"with_face": 0, "without_face": 0, "multi_face": 0, "failures": 0},
            "development": {"with_face": 0, "without_face": 0, "multi_face": 0, "failures": 0},
        }
        for row in manifest["scenes"]:
            split = row["split"]
            st = images[split]
            try:
                faces = extractor.extract((root / row["file"]).read_bytes())
            except Exception:
                st["failures"] += 1
                continue
            if not faces:
                st["without_face"] += 1
                continue
            st["with_face"] += 1
            st["multi_face"] += int(len(faces) > 1)
            cast = set(row["cast"])
            for face in faces:
                if not len(matrix):
                    continue
                scores = matrix @ np.asarray(face.embedding, dtype=np.float32)
                profile_scores = np.full(manifest["gallery_count"], -np.inf, dtype=np.float32)
                np.maximum.at(profile_scores, id_vector - 1, scores)
                n = min(2, len(profile_scores))
                order = np.argpartition(profile_scores, -n)[-n:]
                order = order[np.argsort(profile_scores[order])[::-1]]
                top = int(order[0] + 1)
                value = float(profile_scores[order[0]])
                tie = n > 1 and abs(value - float(profile_scores[order[1]])) <= 1e-6
                observations[split].append((value, top in cast, tie, len(cast) == 1))
        sweep = {
            split: [{"threshold": t, **summarize(observations[split], t)} for t in THRESHOLDS]
            for split in observations
        }
        dev = sweep["development"]
        min_matches = max(10, math.ceil(len(observations["development"]) * 0.10))
        candidates = [
            x
            for x in dev
            if x["faces_with_match"] >= min_matches
            and x["cast_compatibility_precision"] is not None
            and x["cast_compatibility_precision"] >= 0.90
        ]
        selected = (
            max(candidates, key=lambda x: (x["faces_with_match"], -x["threshold"]))["threshold"]
            if candidates
            else None
        )
        scene_counts = {
            s: {
                "scenes": sum(r["split"] == s for r in manifest["scenes"]),
                "single_cast_scenes": sum(
                    r["split"] == s and len(set(r["cast"])) == 1 for r in manifest["scenes"]
                ),
            }
            for s in observations
        }
        return {
            "model_sha256": {
                "detector": os.environ.get("FACE_DETECTOR_SHA256", ""),
                "recognizer": os.environ.get("FACE_RECOGNIZER_SHA256", ""),
            },
            "official_cosine_threshold": 0.363,
            "thresholds": sweep,
            "development_selected_threshold_for_90pct_precision": selected,
            "minimum_development_matches_for_selection": min_matches,
            "holdout_at_selected_threshold": summarize(observations["holdout"], selected)
            if selected is not None
            else None,
            "gallery_profiles": manifest["gallery_count"],
            "gallery_images": len(gallery_files),
            "gallery_profiles_with_face": len(set(gallery_ids)),
            "gallery_without_face_images": gallery_no_face,
            "gallery_profiles_without_face": manifest["gallery_count"] - len(set(gallery_ids)),
            "gallery_multiple_face_images": gallery_multi,
            "gallery_failures": gallery_fail,
            "scene_counts": scene_counts,
            "scene_image_detection": images,
            "total_seconds": round(time.perf_counter() - started, 2),
            "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "interpretation": "scene-cast compatibility only; source credits do not label each visible face",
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
