#!/usr/bin/env python3
"""Measure the face decision layer on real video frames, without writing anything.

Usage:
    python3 tools/measure_video_face_decisions.py --video-id telegram:...:1:2
    python3 tools/measure_video_face_decisions.py --video-id A --video-id B --csv /tmp/decisions.csv

The video is read through the normal pHash path, which already decodes 25 frames
per film; this tool asks it to also keep wider frames, runs the face detector on
them inside the extraction callback (before the frames are cleaned up), scores the
faces against the stored reference galleries and prints the decision the matcher
would take. Nothing is written to the database, no cast entry is created, and the
usual pHash budget, rate limit and daily Telegram counter all still apply, so a
run costs the same transfer as an ordinary pHash.

Videos are named explicitly: this is a measurement tool, not a scheduler.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.performer_gallery_matching import MatchSettings, decide  # noqa: E402
from common.video_face_observations import (  # noqa: E402
    FrameInput,
    observe_frames,
    read_frame,
)
from tools.preview_video_face_matches import gallery_inputs  # noqa: E402

Fingerprint = Callable[..., tuple[Any, int, bytes]]


def video_durations(conn, video_ids: list[str]) -> dict[str, float]:
    """Duration in seconds for each requested video, skipping unknown or untimed ones."""
    rows = conn.execute("SELECT id, provider, duration FROM videos WHERE id = ANY(%s)",
                        (video_ids,)).fetchall()
    durations = {}
    for video_id, provider, duration in rows:
        if str(provider) != "telegram" or not duration or float(duration) <= 0:
            continue
        durations[str(video_id)] = float(duration)
    return durations


def collect_observations(frames: list[dict], detector, settings: MatchSettings):
    """Run the detector on the frames Stage 5 hands over, before they are deleted."""
    inputs = []
    for frame in frames:
        data = read_frame(str(frame.get("path", "")))
        if data is None:
            continue
        inputs.append(FrameInput(timestamp=float(frame.get("timestamp", 0.0)), image_bytes=data))
    return observe_frames(inputs, detector, settings=settings)


def measure(conn, video_ids: list[str], *, fingerprint: Fingerprint, detector,
            settings: MatchSettings, width: int, max_bytes: int, max_frames: int,
            extra: dict | None = None) -> list[dict]:
    """Run one pHash extraction per video and report what the matcher would decide."""
    durations = video_durations(conn, video_ids)
    names, galleries, excluded = gallery_inputs(conn)
    reports = []
    for video_id in video_ids:
        if video_id not in durations:
            reports.append({"video_id": video_id, "skipped": "no_usable_duration"})
            continue
        collected: dict[str, Any] = {}

        def _callback(frames: list[dict], collected=collected) -> None:
            collected["observations"] = collect_observations(frames, detector, settings)

        frames_dir = tempfile.mkdtemp(prefix="face-measure-")
        try:
            fingerprint(video_id, int(round(durations[video_id])), callback=_callback,
                        frames_dir=frames_dir, width=width, max_bytes=max_bytes,
                        max_frames=max_frames, **(extra or {}))
        except Exception as exc:
            reports.append({"video_id": video_id, "error": type(exc).__name__})
            continue
        observations = collected.get("observations")
        if observations is None:
            reports.append({"video_id": video_id, "skipped": "no_frames_extracted"})
            continue
        report = {"video_id": video_id, "duration_seconds": round(durations[video_id], 1),
                  "frames": observations.summary()}
        if observations.observations:
            decision = decide(list(observations.observations), galleries, settings=settings,
                              excluded_performers=excluded)
            decision["performer_name"] = names.get(decision.get("performer_id") or "")
            report["decision"] = decision
        else:
            report["decision"] = {"level": "no_result", "reason": "no_usable_face"}
        reports.append(report)
    return reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video-id", action="append", required=True,
                        help="Video id; repeat for several videos")
    parser.add_argument("--limit-frames", type=int, default=25)
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--max-bytes", type=int, default=64 * 1024 * 1024)
    parser.add_argument("--threshold", type=float, default=0.60)
    parser.add_argument("--margin", type=float, default=0.10)
    parser.add_argument("--resolver-url", default=None)
    parser.add_argument("--csv", default=None, help="Also write one row per video to this file")
    args = parser.parse_args(argv)

    settings = MatchSettings(threshold=args.threshold, margin=args.margin)
    from resolver.biometric_faces import FaceExtractor
    from sync.video_fingerprints import telegram_phash

    def fingerprint(video_id: str, duration: int, *, callback, frames_dir, width,
                    max_bytes, max_frames, **extra) -> tuple[Any, int, bytes]:
        return telegram_phash(video_id, duration, resolver_url=args.resolver_url,
                              ml_frames_dir=frames_dir, ml_frame_width=width,
                              ml_max_bytes=max_bytes, ml_max_frames=max_frames,
                              ml_frame_callback=callback, **extra)

    detector = FaceExtractor()
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        reports = measure(conn, args.video_id, fingerprint=fingerprint, detector=detector,
                          settings=settings, width=args.width, max_bytes=args.max_bytes,
                          max_frames=args.limit_frames)
    finally:
        conn.close()

    for report in reports:
        print(json.dumps(report, sort_keys=True, default=str))
    if args.csv:
        rows = ["video_id,frames_usable,level,reason,score,margin,support,performer_id"]
        for report in reports:
            decision = report.get("decision") or {}
            frames = report.get("frames") or {}
            rows.append(",".join(str(value) for value in (
                report["video_id"], frames.get("faces_usable", 0), decision.get("level", ""),
                decision.get("reason", ""), decision.get("score", ""), decision.get("margin", ""),
                decision.get("support", ""), decision.get("performer_id") or "",
            )))
        Path(args.csv).write_text("\n".join(rows) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
