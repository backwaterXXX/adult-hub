#!/usr/bin/env python3
"""Preview what the decision layer would say about the frames of one video.

Usage:
    python3 tools/preview_video_face_matches.py --frames-dir /tmp/ml-frames
    python3 tools/preview_video_face_matches.py --manifest frames.json

Stage 5 can hand its optional ML frames to a callback as a list of
``{index, timestamp, path, size_bytes}`` entries; this tool accepts either that
manifest or a directory of ``*.jpg`` frames, detects faces, scores them against
the stored reference galleries and prints the decision the matcher would take.

It is a preview only: nothing is written, no cast entry is created, and frames of
a video are never fetched here, so it costs no Telegram budget. Timestamps matter
because support must come from different moments of the video; a directory
without a manifest gets ``--timestamp-step`` spacing, which is an approximation
and is reported as such.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.performer_gallery_matching import (  # noqa: E402
    FrameObservation,
    MatchSettings,
    decide,
)
from common.video_face_observations import (  # noqa: E402
    FrameInput,
    observe_frames,
    read_frame,
)
from tools.benchmark_gallery_decision_layer import (  # noqa: E402
    load_galleries,
    load_photos,
    lookalike_exclusions,
)


def frames_from_directory(directory: str | Path, *, step: float = 1.0) -> list[FrameInput]:
    """Read ``*.jpg`` frames in name order, spacing them by ``step`` seconds."""
    frames = []
    for index, path in enumerate(sorted(Path(directory).glob("*.jpg"))):
        data = read_frame(path)
        if data is not None:
            frames.append(FrameInput(timestamp=index * step, image_bytes=data))
    return frames


def frames_from_manifest(entries: list[dict]) -> list[FrameInput]:
    """Read the Stage 5 callback payload, skipping frames that no longer exist."""
    frames = []
    for entry in entries:
        data = read_frame(str(entry.get("path", "")))
        if data is None:
            continue
        frames.append(FrameInput(timestamp=float(entry.get("timestamp", 0.0)),
                                 image_bytes=data))
    return frames


def gallery_inputs(conn) -> tuple[dict[str, str], dict[str, tuple[float, ...]], set[str]]:
    """Performer names, their centroids, and the performers an automatic match must skip."""
    galleries = load_galleries(conn)
    performer_ids = [row[0] for row in galleries]
    centroids = np.asarray([row[2] for row in galleries], dtype=np.float32)
    names = {row[0]: row[1] for row in galleries}
    photos = load_photos(conn, performer_ids)
    excluded = lookalike_exclusions(performer_ids, centroids, photos)
    plain = {row[0]: tuple(float(value) for value in row[2]) for row in galleries}
    return names, plain, excluded


def preview(conn, frames: list[FrameInput], detector, *,
            settings: MatchSettings | None = None) -> dict:
    settings = settings or MatchSettings()
    observations = observe_frames(frames, detector, settings=settings)
    names, galleries, excluded = gallery_inputs(conn)
    if not observations.observations:
        return {"frames": observations.summary(), "decision": None,
                "reason": "no_usable_face", "galleries": len(galleries)}
    result = decide(list(observations.observations), galleries, settings=settings,
                    excluded_performers=excluded)
    result["performer_name"] = names.get(result.get("performer_id") or "")
    return {
        "frames": observations.summary(),
        "galleries": len(galleries),
        "performers_in_lookalike_groups": len(excluded),
        "evidence": [_evidence(item) for item in observations.observations[:5]],
        "decision": result,
    }


def _evidence(observation: FrameObservation) -> dict:
    return {"timestamp": observation.timestamp, "box_min_side": observation.box_min_side,
            "detector_score": round(observation.detector_score, 3)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--frames-dir", help="Directory with extracted *.jpg frames")
    source.add_argument("--manifest", help="JSON list in the Stage 5 callback format")
    parser.add_argument("--timestamp-step", type=float, default=1.0,
                        help="Spacing assumed when a directory has no timestamps")
    parser.add_argument("--limit", type=int, default=25, help="How many frames to read")
    parser.add_argument("--threshold", type=float, default=0.60)
    parser.add_argument("--margin", type=float, default=0.10)
    args = parser.parse_args(argv)

    if args.manifest:
        try:
            entries = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            parser.error(f"--manifest could not be read: {exc}")
        if not isinstance(entries, list):
            parser.error("--manifest must contain a list of frames")
        frames = frames_from_manifest(entries)[:args.limit]
        timestamp_note = "manifest"
    else:
        if args.timestamp_step <= 0:
            parser.error("--timestamp-step must be positive")
        frames = frames_from_directory(args.frames_dir, step=args.timestamp_step)[:args.limit]
        timestamp_note = f"assumed every {args.timestamp_step:g}s"

    from resolver.biometric_faces import FaceExtractor  # needs the biometric opt-in

    detector = FaceExtractor()
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        report = preview(conn, frames, detector,
                         settings=MatchSettings(threshold=args.threshold,
                                                margin=args.margin))
    finally:
        conn.close()
    print(json.dumps({"ok": True, "timestamps": timestamp_note, "frames_read": len(frames),
                      **report}, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
