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
import resource
import sys
import tempfile
import time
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
from common.performer_gallery_index import decision_inputs  # noqa: E402

Fingerprint = Callable[..., tuple[Any, ...]]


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


def select_videos(conn, limit: int, *, minimum_matched: int = 1) -> list[str]:
    """Pick Telegram videos whose cast includes performers that have a ready gallery.

    The cast is stored as a list of names, so the match is by catalog name. Videos
    with more known performers come first: they are the ones where a hit is
    possible at all, which is what a decision has to be measured on.
    """
    rows = conn.execute("""
        WITH ready AS (
            SELECT lower(c.name) AS name
            FROM performer_reference_galleries AS g
            JOIN performer_catalog AS c ON c.id = g.performer_id
            WHERE g.status = 'ready'
        )
        SELECT v.id, count(DISTINCT lower(cast_member)) AS matched
        FROM videos AS v
        CROSS JOIN LATERAL jsonb_array_elements_text(v.performers) AS cast_member
        JOIN ready ON ready.name = lower(cast_member)
        WHERE v.provider = 'telegram' AND v.duration > 0
        GROUP BY v.id
        HAVING count(DISTINCT lower(cast_member)) >= %s
        ORDER BY matched DESC, v.id
        LIMIT %s
    """, (max(1, minimum_matched), max(1, limit))).fetchall()
    return [str(row[0]) for row in rows]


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
    names, galleries, excluded = decision_inputs(conn)
    reports = []
    for video_id in video_ids:
        if video_id not in durations:
            reports.append({"video_id": video_id, "skipped": "no_usable_duration"})
            continue
        collected: dict[str, Any] = {}

        def _callback(frames: list[dict], collected=collected) -> None:
            collected["observations"] = collect_observations(frames, detector, settings)

        frames_dir = tempfile.mkdtemp(prefix="face-measure-")
        wall_start = time.perf_counter()
        parent_cpu_start = time.process_time()
        child_usage_start = resource.getrusage(resource.RUSAGE_CHILDREN)
        bytes_read = 0
        try:
            fp_result = fingerprint(
                video_id, int(round(durations[video_id])), callback=_callback,
                frames_dir=frames_dir, width=width, max_bytes=max_bytes,
                max_frames=max_frames, **(extra or {}),
            )
            raw_bytes = fp_result[1] if isinstance(fp_result, tuple) and len(fp_result) >= 2 else 0
            bytes_read = int(raw_bytes or 0)
        except Exception as exc:
            wall_ms = round((time.perf_counter() - wall_start) * 1000.0, 2)
            parent_cpu = round(max(0.0, time.process_time() - parent_cpu_start), 4)
            child_end = resource.getrusage(resource.RUSAGE_CHILDREN)
            child_cpu = round(max(0.0, (child_end.ru_utime + child_end.ru_stime) - (child_usage_start.ru_utime + child_usage_start.ru_stime)), 4)
            reports.append({
                "video_id": video_id,
                "error": type(exc).__name__,
                "wall_ms": wall_ms,
                "parent_cpu_seconds": parent_cpu,
                "child_cpu_seconds": child_cpu,
                "total_cpu_seconds": round(parent_cpu + child_cpu, 4),
                "bytes_read": bytes_read,
            })
            continue
        wall_ms = round((time.perf_counter() - wall_start) * 1000.0, 2)
        parent_cpu = round(max(0.0, time.process_time() - parent_cpu_start), 4)
        child_end = resource.getrusage(resource.RUSAGE_CHILDREN)
        child_cpu = round(max(0.0, (child_end.ru_utime + child_end.ru_stime) - (child_usage_start.ru_utime + child_usage_start.ru_stime)), 4)
        total_cpu = round(parent_cpu + child_cpu, 4)
        observations = collected.get("observations")
        if observations is None:
            reports.append({
                "video_id": video_id,
                "skipped": "no_frames_extracted",
                "wall_ms": wall_ms,
                "parent_cpu_seconds": parent_cpu,
                "child_cpu_seconds": child_cpu,
                "total_cpu_seconds": total_cpu,
                "cpu_seconds": total_cpu,
                "bytes_read": bytes_read,
            })
            continue
        report = {
            "video_id": video_id,
            "duration_seconds": round(durations[video_id], 1),
            "wall_ms": wall_ms,
            "parent_cpu_seconds": parent_cpu,
            "child_cpu_seconds": child_cpu,
            "total_cpu_seconds": total_cpu,
            "cpu_seconds": total_cpu,
            "bytes_read": bytes_read,
            "cost_note": "wall_ms includes pHash extraction and I/O; do not attribute the entire pHash difference to face analysis.",
            "frames": observations.summary(),
        }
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
    parser.add_argument("--video-id", action="append", default=None,
                        help="Video id; repeat for several videos")
    parser.add_argument("--sample", type=int, default=None,
                        help="Instead of --video-id, measure this many videos whose cast has galleries")
    parser.add_argument("--min-matched", type=int, default=1,
                        help="With --sample, require this many cast members to have a gallery")
    parser.add_argument("--select-only", action="store_true",
                        help="With --sample, only print the chosen video ids")
    parser.add_argument("--limit-frames", type=int, default=25)
    parser.add_argument("--extra-samples", type=int, default=0,
                        help="Extra ML frames between pHash positions (0 or 1)")
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--max-bytes", type=int, default=64 * 1024 * 1024)
    parser.add_argument("--threshold", type=float, default=0.60)
    parser.add_argument("--margin", type=float, default=0.10)
    parser.add_argument("--ambiguity-ratio", type=float, default=0.9)
    parser.add_argument("--resolver-url", default=None)
    parser.add_argument("--csv", default=None, help="Also write one row per video to this file")
    args = parser.parse_args(argv)

    if bool(args.video_id) == bool(args.sample):
        parser.error("pass either --video-id or --sample")

    settings = MatchSettings(threshold=args.threshold, margin=args.margin,
                             ambiguity_ratio=args.ambiguity_ratio)
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        video_ids = list(args.video_id) if args.video_id else select_videos(
            conn, args.sample, minimum_matched=args.min_matched)
        if args.select_only:
            print(json.dumps({"ok": True, "selected": video_ids}, sort_keys=True))
            return 0
        if not video_ids:
            print(json.dumps({"ok": False, "error_type": "NoVideosSelected"}, sort_keys=True))
            return 1

        from resolver.biometric_faces import FaceExtractor
        from sync.video_fingerprints import telegram_phash

        def fingerprint(video_id: str, duration: int, *, callback, frames_dir, width,
                        max_bytes, max_frames, **extra) -> tuple[Any, int, bytes]:
            return telegram_phash(video_id, duration, resolver_url=args.resolver_url,
                                  ml_frames_dir=frames_dir, ml_frame_width=width,
                                  ml_max_bytes=max_bytes, ml_max_frames=max_frames,
                                  ml_extra_samples=args.extra_samples,
                                  ml_frame_callback=callback, **extra)

        detector = FaceExtractor()
        reports = measure(conn, video_ids, fingerprint=fingerprint, detector=detector,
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
