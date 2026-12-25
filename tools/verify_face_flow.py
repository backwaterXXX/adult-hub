#!/usr/bin/env python3
"""Walk one controlled film through the whole biometric path, and report.

Usage (inside the resolver image, with the models and both databases reachable):

    python3 tools/verify_face_flow.py --video-id telegram:verify:1:1

Stages, each printed as one JSON object so a failure names itself:

1. reference images of one performer are read from the production catalogue
   (read-only) and written as the frames a finished extraction would leave;
2. ``resolver.face_analysis_entry.analyse`` detects and embeds them with the real
   YuNet/SFace models - the same entry point the worker calls in its own process;
3. ``evaluate_face_shadow`` scores them against the real production galleries
   (read-only) and writes the decision, the evidence and the cast proposal into
   the *test* database, so nothing here touches production rows;
4. the proposal is approved, reverted and read back, which is the reviewer's path
   minus the panel that Stage 6.2 still has to build.

The point is the acceptance the production history cannot give: one film, known
identity, every stage observed, and the decision and its proposal written by the
code that writes them in production.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.performer_gallery_index import decision_inputs  # noqa: E402
from common.proposals import decide_proposal, list_proposals, revert_proposal  # noqa: E402
from common.video_face_evidence import load_moment_ledger  # noqa: E402
from resolver.face_analysis_entry import analyse  # noqa: E402
from resolver.face_shadow import evaluate_face_shadow  # noqa: E402
from sync.video_fingerprints import ml_frame_manifest_path  # noqa: E402

MAX_REFERENCE_BYTES = 8 * 1024 * 1024


def _pick_performer(conn, performer_id: str | None) -> tuple[str, list[str]]:
    """A performer with a ready gallery and at least two single-face references."""
    query = """
        SELECT r.performer_id, r.source_url
        FROM performer_reference_images r
        JOIN performer_reference_galleries g ON g.performer_id = r.performer_id
        WHERE r.active AND r.face_count = 1 AND g.status = 'ready'
          AND r.source_url IS NOT NULL AND r.local_path IS NULL
          %s
        ORDER BY r.performer_id, r.created_at
    """
    clause, params = ("AND r.performer_id = %s", (performer_id,)) if performer_id else ("", ())
    chosen: dict[str, list[str]] = {}
    for row in conn.execute(query % clause, params).fetchall():
        chosen.setdefault(str(row[0]), []).append(str(row[1]))
    for candidate, urls in chosen.items():
        if len(urls) >= 2:
            return candidate, urls[:4]
    raise SystemExit("No performer with a ready gallery and two single-face references")


def _write_frames(frames_dir: str, urls: list[str]) -> list[dict]:
    """Download the references and lay them out as kept extraction frames."""
    frames = []
    for index, url in enumerate(urls):
        request = urllib.request.Request(url, headers={"User-Agent": "adult-hub-verify/1"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read(MAX_REFERENCE_BYTES + 1)
        if len(payload) > MAX_REFERENCE_BYTES:
            raise RuntimeError(f"Reference image too large: {len(payload)} bytes")
        path = os.path.join(frames_dir, f"frame_{index:02d}.jpg")
        Path(path).write_bytes(payload)
        frames.append({"path": path, "timestamp": round(10.0 + 10.0 * index, 3)})
    manifest = {"frames": frames, "width": 0, "skipped": 0}
    with open(ml_frame_manifest_path(frames_dir), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle)
    return frames


def _seed_target(conn, video_id: str, job_id: str, performer_id: str, name: str,
                 duration: int = 1800) -> None:
    """The rows a real job would already have when the analysis runs.

    A proposal names a performer, so the catalogue row has to exist too - without
    it the queue silently refuses the claim and the flow looks broken for a reason
    that has nothing to do with biometrics.
    """
    source, _, source_id = performer_id.partition(":")
    conn.execute(
        "INSERT INTO performer_catalog (id, source, source_id, name) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (id) DO NOTHING",
        (performer_id, source or "stashdb", source_id or performer_id, name))
    conn.execute(
        "INSERT INTO videos (id, provider, title, source_filename, duration)"
        " VALUES (%s, 'telegram', 'Verification film', 'verify.mp4', %s)"
        " ON CONFLICT (id) DO NOTHING", (video_id, duration))
    conn.execute(
        "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
        " duration_us, submitted_by_user_id, state, job_kind, processing_started_at,"
        " processing_duration_ms, fingerprint)"
        " VALUES (%s, %s, 'stash-v1', 'default', %s, 'verify', 'done', 'phash',"
        " CURRENT_TIMESTAMP, 1000, '0123456789abcdef')"
        " ON CONFLICT (id) DO NOTHING",
        (job_id, video_id, duration * 1_000_000))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--performer", help="performer id to claim (default: first usable)")
    parser.add_argument("--video-id", default="telegram:verify:1:1")
    parser.add_argument("--job-id", default="p-verify-face-flow")
    parser.add_argument("--test-url", default=os.getenv("TEST_DATABASE_URL", ""),
                        help="database the decision and proposal are written to")
    args = parser.parse_args()
    if not args.test_url:
        raise SystemExit("TEST_DATABASE_URL is required: nothing is written to production")

    report: dict = {"video_id": args.video_id, "job_id": args.job_id, "stages": {}}
    production = db.connect()
    target = db.connect(args.test_url)
    frames_dir = tempfile.mkdtemp(prefix="verify-frames-")
    try:
        performer_id, urls = _pick_performer(production, args.performer)
        report["performer_id"] = performer_id
        report["stages"]["references"] = {"images": len(urls)}
        _write_frames(frames_dir, urls)
        started = time.monotonic()
        shadow_payload = analyse({"video_id": args.video_id, "frames_dir": frames_dir})
        report["stages"]["analysis"] = {
            "seconds": round(time.monotonic() - started, 2),
            "status": shadow_payload.get("status"),
            "reason": shadow_payload.get("reason"),
            "frames": shadow_payload.get("frames"),
            "observations": len(shadow_payload.get("observations") or []),
            "model_version": str(shadow_payload.get("model_version", ""))[:48],
        }
        if shadow_payload.get("status") != "ok":
            report["verdict"] = "analysis did not produce observations"
            print(json.dumps(report, indent=2, sort_keys=True))
            return 1

        name_row = production.execute(
            "SELECT name FROM performer_catalog WHERE id = %s", (performer_id,)).fetchone()
        name = str(name_row[0]) if name_row else performer_id
        report["performer_name"] = name
        _seed_target(target, args.video_id, args.job_id, performer_id, name)
        target.commit()

        def gallery_loader(_conn):
            names, galleries, excluded = decision_inputs(production)
            return galleries, excluded

        started = time.monotonic()
        summary = evaluate_face_shadow(args.test_url, args.job_id, shadow_payload,
                                       gallery_loader=gallery_loader)
        report["stages"]["decision"] = {
            "seconds": round(time.monotonic() - started, 2), **summary,
        }
        report["stages"]["decision"]["frames"] = summary.get("frames")

        decision_row = target.execute(
            "SELECT level, reason, performer_id, score, support FROM video_face_decisions"
            " WHERE job_id = %s ORDER BY created_at DESC LIMIT 1", (args.job_id,)).fetchone()
        report["stages"]["stored_decision"] = decision_row and {
            "level": decision_row[0], "reason": decision_row[1],
            "performer_id": decision_row[2],
            "score": None if decision_row[3] is None else round(float(decision_row[3]), 4),
            "support": int(decision_row[4]),
        }
        pending = list_proposals(target, kind="cast", status="pending", limit=5)
        report["stages"]["proposal"] = [
            {"proposal_id": row["proposal_id"], "performer_id": row["performer_id"],
             "source": row["source"], "confidence": row["confidence"],
             "payload_name": (row["payload"] or {}).get("performer_name")}
            for row in pending
        ]
        # raport-face-moments-2512: one row used to mean one crop per job, so a count
        # could not tell "no data" from "measured zero" nor show the moments the run
        # actually certified. The ledger answers all three.
        ledger = load_moment_ledger(target, args.job_id)
        report["stages"]["evidence"] = {
            "rows": len(ledger["moments"]),
            "run_number": ledger["run_number"],
            "status": ledger["status"],
            "independent_moments": ledger["independent_moment_count"],
            "crops_retained": ledger["crops_retained"],
            "crops_missing": ledger["crops_missing"],
            "moment_timestamps": [item["timestamp_seconds"] for item in ledger["moments"]],
        }
        report["stages"]["evidence_rows"] = len(ledger["moments"])
        if not pending:
            report["verdict"] = "no proposal: the decision did not name a performer"
            print(json.dumps(report, indent=2, sort_keys=True))
            return 1

        proposal_id = pending[0]["proposal_id"]
        approved = decide_proposal(target, proposal_id, status="approved",
                                   actor="verify", note="controlled material")
        target.commit()
        reverted = revert_proposal(target, proposal_id, actor="verify",
                                   note="flow check")
        target.commit()
        events = [row[0] for row in target.execute(
            "SELECT action FROM video_proposal_events WHERE proposal_id = %s"
            " ORDER BY event_id", (proposal_id,)).fetchall()]
        report["stages"]["reviewer"] = {
            "approved": approved, "reverted_from": reverted,
            "events": events,
            "back_in_queue": bool(list_proposals(target, kind="cast", status="pending",
                                                 limit=50)),
        }
        report["verdict"] = "flow complete up to the panel that Stage 6.2 still owes"
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    finally:
        target.close()
        production.rollback()
        production.close()
        shutil.rmtree(frames_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
