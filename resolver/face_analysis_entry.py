"""Run the face analysis for one pHash job in its own process.

The detector is the slowest and least predictable part of the biometric step: a
model that stalls used to hold the whole pHash subprocess open, so a bad frame or
a loaded CPU could cost the fingerprint itself. Extraction now leaves its frames
behind and this entry reads them, which means a stalled detector can only lose the
shadow analysis - the fingerprint is already stored by the time this runs.

Input (stdin, JSON): ``{"video_id": "...", "frames_dir": "..."}``.
Output (stdout, JSON): the same payload ``evaluate_face_shadow`` takes from the
in-process callback, so the parent does not care which path produced it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import transfer_priority  # noqa: E402 - path set up above
from resolver.face_shadow import (  # noqa: E402 - path set up above
    PLAYBACK_DEFERRED_REASON,
    collect_shadow_observations,
    detection_budget_seconds,
    playback_cut_short,
)
from sync.video_fingerprints import ml_frame_manifest_path  # noqa: E402


def load_frames(frames_dir: str) -> list[dict]:
    """The frames a finished extraction left behind, oldest first."""
    path = ml_frame_manifest_path(frames_dir)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError):
        return []
    frames = [frame for frame in manifest.get("frames") or []
              if isinstance(frame, dict) and os.path.isfile(str(frame.get("path", "")))]
    return sorted(frames, key=lambda frame: float(frame.get("timestamp") or 0.0))


def analyse(payload: dict, *, detector_factory=None) -> dict:
    """Detect and embed the faces in the frames of one job, JSON-safe."""
    video_id = str(payload.get("video_id") or "")
    frames = load_frames(str(payload.get("frames_dir") or ""))
    if not frames:
        return {"status": "skipped", "reason": "no_frames_extracted", "video_id": video_id}
    try:
        if detector_factory is None:
            from resolver.biometric_faces import FaceExtractor

            detector = detector_factory_used = FaceExtractor()
        else:
            detector = detector_factory_used = detector_factory()
    except Exception as exc:
        return {"status": "skipped", "reason": type(exc).__name__, "video_id": video_id}
    budget = detection_budget_seconds()
    deadline = time.monotonic() + budget if budget > 0 else None
    try:
        # The child outlives the claim: the worker checked the ledger before taking the
        # row, but a viewer that starts while the film is being scored has to be served
        # by the frames still to come, not by the ones already spent.
        result = collect_shadow_observations(frames, detector, deadline=deadline,
                                            cancel=transfer_priority.playback_active)
    except Exception as exc:
        return {"status": "skipped", "reason": type(exc).__name__, "video_id": video_id}
    if playback_cut_short(result):
        # Not a skip: the row goes back to the queue with its attempt and its frames,
        # so the next quiet window scores the whole film.
        result["status"] = "deferred"
        result["reason"] = PLAYBACK_DEFERRED_REASON
    result["video_id"] = video_id
    result["model_version"] = str(getattr(detector_factory_used, "model_version", "unknown"))
    return result


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        result = analyse(payload)
    except Exception as exc:  # a broken analysis must never look like a crash
        result = {"status": "skipped", "reason": type(exc).__name__,
                  "video_id": str(payload.get("video_id") or "")}
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
