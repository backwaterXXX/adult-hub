#!/usr/bin/env python3
"""Gather the live facts the cover priority planner needs, read-only.

Usage:
    python3 tools/cover_priority_facts.py --input-dir DIR --out facts.json \
        [--media-base /app/adult-hub/media/adult] [--frames-root DIR]

Every database statement runs inside one transaction that is opened READ ONLY, has
a statement timeout, is verified by ``SHOW transaction_read_only`` and is closed
with ROLLBACK. The collector prints the check result and stops if PostgreSQL ever
reports anything but ``on``.

The output file names films and performers and carries frame-directory paths, so it
is private by construction: it is meant to live under a 0700 directory and to never
reach the repository. Only the planner's aggregate report is shareable.

A frame directory is only counted when it could actually be listed. If the root is
not readable by this user the probe reports ``probed: false`` and the planner treats
the film as having no frames, which is the honest reading of "we cannot see them".
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

PHASH_ALGORITHM_VERSION = "stash-phash-689a6b400625d6da2afb58a7f908c88bcdb6f8ab-v2"
PHASH_DECODER_PROFILE = "resolver-ffmpeg-stash-v2"
STATEMENT_TIMEOUT = "90s"
FRAME_SUFFIXES = {".jpg", ".jpeg", ".png"}


def sql_quote(values: list[str]) -> str:
    return ",".join("'" + str(value).replace("'", "''") + "'" for value in values)


def run_readonly(sql: str, *, container: str = "postgres", database: str = "adulthub") -> list[list[str]]:
    """One READ ONLY transaction, verified, always rolled back."""
    body = sql.strip()
    if not body.endswith(";"):
        body += ";"
    script = (f"BEGIN READ ONLY;\nSET LOCAL statement_timeout='{STATEMENT_TIMEOUT}';\n"
              f"SHOW transaction_read_only;\n{body}\nROLLBACK;\n")
    proc = subprocess.run(
        ["docker", "exec", "-i", "-u", "postgres", container, "psql", "-X", "-A", "-t",
         "-v", "ON_ERROR_STOP=1", "-d", database],
        input=script, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"read-only query failed: {proc.stderr[-400:]}")
    lines = proc.stdout.splitlines()
    # The preamble is BEGIN, SET and the read-only confirmation; nothing runs unless
    # PostgreSQL itself answered 'on'.
    if not lines or lines[0] != "BEGIN" or lines[2] != "on":
        raise SystemExit("transaction_read_only was not confirmed 'on'; aborting")
    body = lines[3:]
    if body and body[-1] == "ROLLBACK":
        body = body[:-1]
    return [line.split("|") for line in body]


def db_facts(vids: list[str], performers: list[str]) -> tuple[dict[str, dict], set[str], set[str]]:
    """Per-film live database facts, plus the live gallery and lookalike membership."""
    v, p = sql_quote(vids), sql_quote(performers)
    facts: dict[str, dict] = {vid: {} for vid in vids}

    for row in run_readonly(f"""
        SELECT s.video_id,
               (SELECT count(*) FROM video_performers x WHERE x.video_id=s.video_id) > 0,
               (SELECT count(*) FROM video_face_decisions d WHERE d.video_id=s.video_id) > 0,
               GREATEST(s.artwork_width, s.artwork_height) >= 480,
               COALESCE(v.provider='telegram', false),
               COALESCE(v.duration, 0),
               COALESCE(v.file_size_bytes, 0),
               CASE WHEN v.id IS NULL THEN 'missing'
                    WHEN v.playable = 1 THEN 'yes'
                    WHEN v.playable = 0 THEN 'no' ELSE 'unknown' END,
               COALESCE((SELECT a.status FROM video_availability_checks a
                          WHERE a.video_id = s.video_id
                          ORDER BY a.checked_at DESC, a.id DESC LIMIT 1), 'unchecked'),
               s.file_path, s.artwork_sha256
        FROM synced_files s LEFT JOIN videos v ON v.id = s.video_id
        WHERE s.video_id IN ({v})"""):
        if len(row) < 11:
            continue
        entry = facts.setdefault(row[0], {})
        entry["has_cast"] = row[1] == "t"
        entry["has_decision"] = row[2] == "t"
        entry["in_band"] = row[3] == "t"
        entry["provider_telegram"] = row[4] == "t"
        entry["duration"] = int(float(row[5] or 0))
        entry["file_size_bytes"] = int(float(row[6] or 0))
        entry["playable_state"] = row[7]
        entry["availability"] = row[8]
        entry["file_path"] = row[9]
        entry["artwork_sha256"] = row[10]

    ready = {r[0] for r in run_readonly(
        f"SELECT DISTINCT performer_id FROM performer_reference_galleries "
        f"WHERE status='ready' AND performer_id IN ({p})")}
    excluded = {r[0] for r in run_readonly(
        f"SELECT DISTINCT performer_id FROM performer_lookalike_exclusions WHERE performer_id IN ({p})")}

    complete = {r[0] for r in run_readonly(f"""
        SELECT p.video_id FROM video_phash_provenance p
        JOIN video_fingerprints f ON f.video_id = p.video_id AND f.algorithm = 'PHASH'
        WHERE p.video_id IN ({v})
          AND p.generator_version = '{PHASH_ALGORITHM_VERSION}:{PHASH_DECODER_PROFILE}'
          AND p.fingerprint = f.fingerprint""")}

    # Mirrors the real queries: the scheduled upsert only looks at the current
    # algorithm version and decoder profile, only at job_kind 'phash', and only an
    # ACTIVE row owned by somebody else holds the slot. A finished foreign row is
    # taken over, so it is a note and never a block.
    for row in run_readonly(f"""
        SELECT j.video_id,
               bool_or(j.job_kind='phash' AND j.state IN ('queued','processing')
                       AND j.submitted_by_user_id IS DISTINCT FROM 'phash-generation'),
               bool_or(j.job_kind='combined' AND j.state IN ('queued','processing')),
               bool_or(j.job_kind='phash' AND j.state='done'
                       AND j.submitted_by_user_id IS DISTINCT FROM 'phash-generation'),
               max(j.attempts) FILTER (WHERE j.state='failed'),
               max(j.error_code) FILTER (WHERE j.state='failed'),
               bool_or(j.state='failed')
        FROM video_phash_jobs j
        WHERE j.video_id IN ({v}) AND j.algorithm_version='{PHASH_ALGORITHM_VERSION}'
          AND j.decoder_profile='{PHASH_DECODER_PROFILE}'
        GROUP BY j.video_id"""):
        entry = facts.setdefault(row[0], {})
        entry["phash_job"] = {"foreign_active": row[1] == "t", "combined_active": row[2] == "t",
                              "foreign_done": row[3] == "t", "attempts": int(row[4] or 0),
                              "state": "failed" if row[6] == "t" else "", "error_code": row[5] or ""}

    analysis = {r[0]: r[1] for r in run_readonly(
        f"SELECT DISTINCT video_id, frames_dir FROM video_face_analysis_jobs WHERE video_id IN ({v})")}
    evidence = {r[0]: int(r[1]) for r in run_readonly(
        f"SELECT video_id, count(DISTINCT floor(timestamp_seconds)) FROM video_face_evidence "
        f"WHERE video_id IN ({v}) GROUP BY video_id")}

    for vid, entry in facts.items():
        entry["fingerprint_complete"] = vid in complete
        entry.setdefault("phash_job", {})
        entry["analysis_row"] = vid in analysis
        entry["frames_dir"] = analysis.get(vid)
        entry["stored_moments"] = evidence.get(vid, 0)
    return facts, ready, excluded


def probe_frames(frames_dir: str | None, frames_root: Path | None) -> dict:
    """Count frames only when the directory can actually be listed."""
    if not frames_dir:
        return {"probed": True, "present": False, "frame_files": 0, "distinct_moments": 0}
    directory = Path(frames_dir)
    if frames_root is not None:
        directory = Path(frames_root) / Path(str(frames_dir)).name
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return {"probed": False, "present": None, "frame_files": 0, "distinct_moments": 0,
                "error": "unreadable"}
    files = [e for e in entries if e.is_file() and Path(e.name).suffix.lower() in FRAME_SUFFIXES]
    return {"probed": True, "present": True, "frame_files": len(files),
            "distinct_moments": len({Path(e.name).stem for e in files})}


def artwork_facts(entry: dict, media_base: Path | None) -> dict:
    """Hash the cover bytes on disk and compare with what the database declares."""
    declared_sha = entry.get("artwork_sha256") or ""
    relative = Path(entry.get("file_path") or "")
    if media_base is None or not relative.parts:
        return {"exists": None, "sha_matches": None, "ref_matches": None}
    if relative.is_absolute() or ".." in relative.parts:
        return {"exists": False, "sha_matches": False, "ref_matches": False,
                "error": "unsafe_path"}
    try:
        data = (media_base / relative).read_bytes()
    except OSError:
        return {"exists": False, "sha_matches": None, "ref_matches": None}
    return {"exists": True, "sha_matches": bool(declared_sha)
            and sha256(data).hexdigest() == declared_sha,
            "ref_matches": bool(declared_sha) and declared_sha[:12] == entry.get("image_ref", ""),
            "bytes": len(data)}


def collect(input_dir: Path, media_base: Path | None, frames_root: Path | None) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools import cover_priority_plan as planner

    records = planner.film_records(planner.load_rows(input_dir / "candidates.jsonl"))
    vids = sorted(records)
    performers = sorted({r["performer_id"] for r in records.values() if r["performer_id"]})
    facts, ready, excluded = db_facts(vids, performers)
    for vid in vids:
        entry = facts.setdefault(vid, {})
        entry["performer_id"] = records[vid]["performer_id"]
        entry["image_ref"] = records[vid]["image_ref"]
        entry["artwork_row"] = bool(entry.get("file_path"))
        entry["gallery_ready"] = entry["performer_id"] in ready
        entry["lookalike_excluded"] = entry["performer_id"] in excluded
        entry["artwork"] = artwork_facts(entry, media_base)
        entry["frames_probe"] = probe_frames(entry.get("frames_dir"), frames_root)
    return facts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--media-base", type=Path)
    parser.add_argument("--frames-root", type=Path)
    args = parser.parse_args(argv)

    facts = collect(args.input_dir, args.media_base, args.frames_root)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(facts, sort_keys=True), encoding="utf-8")
    args.out.chmod(0o600)
    print(json.dumps({"films": len(facts),
                      "artwork_missing": sum(1 for f in facts.values()
                                             if (f.get("artwork") or {}).get("exists") is False),
                      "sha_drift": sum(1 for f in facts.values()
                                       if (f.get("artwork") or {}).get("sha_matches") is False),
                      "frames_seen": sum(1 for f in facts.values()
                                         if (f.get("frames_probe") or {}).get("frame_files")),
                      "probes_unreadable": sum(1 for f in facts.values()
                                               if (f.get("frames_probe") or {}).get("probed") is False)},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
