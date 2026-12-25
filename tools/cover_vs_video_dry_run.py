#!/usr/bin/env python3
"""Dry-run: cover-image SFace candidates against already existing video results.

Reads the frozen cover scan (``~/.local/state/adult-hub/sface-covers-2512``, verified
against its ``READY`` marker and ``SCHEMA.md``), collects the video-side measurements that
*already exist* - decisions, stored frame crops with their seek positions, analysis jobs -
through short read-only PostgreSQL sessions, and classifies every cover candidate film with
``tools/cover_vs_video_independence``.

Guarantees:
* no writes anywhere: every query runs inside ``BEGIN READ ONLY`` with a confirmed
  ``transaction_read_only = on``, a statement/lock timeout and a ``ROLLBACK``; media files
  are only ``stat``-ed and frame directories only listed;
* no downloads, no frame extraction, no queues, no new scans, no flags, no cast changes;
* aggregate output only: the emitted JSON holds counters and reason codes, never a film id,
  an image reference, a performer id, a path or a name - a self-check refuses to emit
  anything shaped like a unit record.

Usage:
    python3 -I tools/cover_vs_video_dry_run.py [--input-dir DIR] [--out-dir DIR]
        [--no-write] [--limit N]
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.cover_vs_video_independence import (  # noqa: E402
    VERDICT_COMPARE,
    VERDICT_NO_BASE,
    VERDICT_NO_MATERIAL,
    VERDICT_NO_TIMING,
    VERDICT_NOT_INDEPENDENT,
    VERDICT_NOT_COMPARABLE,
    VERDICT_WITHDRAWN,
    CoverSide,
    FrameRecord,
    Thresholds,
    VideoSide,
    compare_film,
    distinct_moments,
    resolve_canonical,
)

KNOWN_CATEGORIES = frozenset((VERDICT_COMPARE, VERDICT_NO_BASE, VERDICT_NO_TIMING,
                              VERDICT_NO_MATERIAL, VERDICT_NOT_INDEPENDENT,
                              VERDICT_NOT_COMPARABLE, VERDICT_WITHDRAWN))

PSQL = ["docker", "exec", "-i", "-u", "postgres", "postgres", "psql", "-X", "-q", "-A", "-t",
        "-F", "|", "-v", "ON_ERROR_STOP=1", "-d", "adulthub"]
IMAGE_DEFAULT = "92fa5ca89e97"
SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
THRESHOLD_FIELDS = ("threshold", "margin", "minimum_support_frames", "minimum_frame_gap_seconds")
VIDEO_SUFFIXES = (".mp4", ".mkv", ".mov", ".webm", ".ts", ".m4v", ".avi")
# Anything that would turn an aggregate report back into a unit record.
LEAK_PATTERNS = (
    re.compile(r"telegram:-?\d+:\d+:\d+", re.MULTILINE),
    re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{12}|[0-9a-f]{64})(?![0-9a-f])"),
    re.compile(r"(?:stashdb|fansdb|local|theporndb):[0-9A-Za-z_-]", re.MULTILINE),
    re.compile(r"(?<![A-Za-z0-9_-])/[A-Za-z0-9_. -]+/[A-Za-z0-9_. -]+", re.MULTILINE),
)
BANNED_KEYS = ("path", "file_path", "name", "title", "url", "embedding", "vector",
               "image_bytes", "crop", "video_id", "image_ref", "performer_id", "job_id",
               "frames_dir", "alias", "canonical")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sql_list(values) -> str | None:
    """Quote technical ids for an ANY(ARRAY[...]) test; refuse anything oddly shaped."""
    cleaned = sorted({str(value) for value in values if value})
    for value in cleaned:
        if not SAFE_ID.match(value):
            raise ValueError("refusing to inline an unqualified identifier")
    if not cleaned:
        return None
    return "ARRAY[" + ",".join("'" + value + "'" for value in cleaned) + "]"


def psql_rows(sql: str, *, statement_timeout: str, wall_timeout: int) -> list[list[str]]:
    session = "\n".join((
        "BEGIN READ ONLY;",
        f"SET LOCAL statement_timeout='{statement_timeout}';",
        "SET LOCAL lock_timeout='3s';",
        "SET LOCAL idle_in_transaction_session_timeout='30s';",
        "SHOW transaction_read_only;",  # -q keeps this first, so the check below is meaningful
        sql.strip().rstrip(";") + ";",
        "ROLLBACK;",
    ))
    proc = subprocess.run(PSQL, input=session, capture_output=True, text=True,
                          timeout=wall_timeout, check=False)
    if proc.returncode != 0:
        # The server message can name a row; only its fingerprint is reported.
        raise RuntimeError(f"read-only query failed rc={proc.returncode} "
                           f"stderr_digest={hashlib.sha256(proc.stderr.encode()).hexdigest()[:12]}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines or lines[0].strip() != "on":
        raise RuntimeError("transaction_read_only was not confirmed as on")
    return [line.split("|") for line in lines[1:]]


def scalar(sql: str, *, statement_timeout: str, wall_timeout: int) -> int | None:
    rows = psql_rows(sql, statement_timeout=statement_timeout, wall_timeout=wall_timeout)
    return int(rows[0][0]) if rows and rows[0] and rows[0][0] != "" else None


def probe_production_thresholds(image: str, wall_timeout: int) -> dict:
    """Take MatchSettings() from the deployed v0.8.17 image rather than trusting a copy."""
    code = ("from common.performer_gallery_matching import MatchSettings;import json;"
            "s=MatchSettings();print(json.dumps({'threshold':s.threshold,'margin':s.margin,"
            "'minimum_support_frames':s.minimum_support_frames,"
            "'minimum_frame_gap_seconds':s.minimum_frame_gap_seconds,"
            "'source':'live-image-MatchSettings'}))")
    proc = subprocess.run(["docker", "run", "--rm", "--pull=never", "--network", "none",
                           "--cpus", "1", "--memory", "512m", "--user", "1000:1000",
                           "--entrypoint", "python3", image, "-I", "-c", code],
                          capture_output=True, text=True, timeout=wall_timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"threshold probe failed rc={proc.returncode}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def thresholds_from_artifact(settings: dict) -> dict:
    values = {field: settings.get(field) for field in THRESHOLD_FIELDS}
    if all(values[field] is not None for field in THRESHOLD_FIELDS):
        values["source"] = "scan-artifact-summary"
        return values
    return {}


def build_thresholds(artifact: dict, live: dict | None) -> tuple[Thresholds, str]:
    """Prefer the live production numbers; fall back only to the pinned artifact numbers."""
    for candidate in (live or {}, artifact):
        if all(field in candidate for field in THRESHOLD_FIELDS):
            matches = bool(live and artifact) and all(
                candidate[field] == artifact.get(field) for field in THRESHOLD_FIELDS)
            return (Thresholds(**{field: candidate[field] for field in THRESHOLD_FIELDS},
                               declared=True, source=candidate["source"])), (
                "live_and_artifact_agree" if matches else "single_source")
    return Thresholds(), "unavailable"


def schema_fields(text: str) -> set[str]:
    """Field names the SCHEMA.md table documents, so nothing undeclared is trusted."""
    return set(re.findall(r"^\|\s*`([a-z_]+)`\s*\|", text, re.MULTILINE))


def load_scan(input_dir: Path) -> dict:
    paths = {name: input_dir / name for name in
             ("READY", "SCHEMA.md", "candidates.jsonl", "summary.json", "dropped.jsonl")}
    for name, path in paths.items():
        if not path.is_file():
            raise RuntimeError(f"input artifact missing: {name}")
    ready = json.loads(paths["READY"].read_text(encoding="utf-8"))
    summary = json.loads(paths["summary.json"].read_text(encoding="utf-8"))
    schema = paths["SCHEMA.md"].read_text(encoding="utf-8")
    digest = sha256_file(paths["candidates.jsonl"])
    if ready.get("status") != "verified":
        raise RuntimeError("READY does not report status=verified")
    rows = [json.loads(line) for line in
            paths["candidates.jsonl"].read_text(encoding="utf-8").splitlines() if line.strip()]
    documented = schema_fields(schema)
    seen = {key for row in rows for key in row}
    return {"ready": ready, "summary": summary, "rows": rows, "candidates_digest": digest,
            "fingerprint_matches": ready.get("determinism_sha256") == digest,
            "schema_clean": seen <= documented,
            "undeclared_fields": sorted(seen - documented),
            "documented_fields": sorted(documented)}


def media_probe(media_dir: Path) -> dict:
    """Does any local video material exist at all? One listing, nothing opened."""
    if not media_dir.is_dir():
        return {"media_dir_present": False, "local_video_files": 0, "media_dir_entries": 0}
    videos = entries = 0
    for name in os.listdir(media_dir):
        entries += 1
        if name.lower().endswith(VIDEO_SUFFIXES):
            videos += 1
    return {"media_dir_present": True, "media_dir_entries": entries, "local_video_files": videos}


def dir_has_frames(directory: str) -> bool:
    try:
        path = Path(directory)
        if not path.is_dir():
            return False
        return any(entry.suffix.lower() in (".jpg", ".jpeg", ".png") for entry in path.iterdir())
    except OSError:
        return False


def crop_coverage_proof(rows: list[list[str]], gap: float | None) -> dict:
    """Whether stored frame crops could certify separated moments, counted not assumed."""
    stamps: dict[str, list[float]] = {}
    for row in rows:
        if row[2]:
            stamps.setdefault(row[0], []).append(float(row[2]))
    # Without a known operating point there is no gap to test, so nothing is certified.
    moments = {video_id: distinct_moments(values, gap) for video_id, values in stamps.items()} \
        if gap is not None else {}
    return {
        "crops_recorded": len(rows),
        "crops_with_timestamp": sum(len(values) for values in stamps.values()),
        "videos_with_crops": len(stamps),
        "crops_per_video_max": max((len(values) for values in stamps.values()), default=0),
        "videos_with_two_or_more_crops": sum(1 for values in stamps.values() if len(values) >= 2),
        "videos_with_two_separated_crops": (
            sum(1 for value in moments.values() if value >= 2) if gap is not None else None),
        "required_frame_gap_seconds": gap,
    }


def fetch_existing_video_measurements(statement_timeout: str, wall_timeout: int) -> dict:
    """The four small tables that hold prior video-side results, plus proof counters."""
    kwargs = {"statement_timeout": statement_timeout, "wall_timeout": wall_timeout}
    decisions = psql_rows(
        "SELECT video_id, job_id, model_version, threshold::text, required_margin::text,"
        " level, reason, coalesce(performer_id,''), coalesce(score::text,''),"
        " coalesce(score_margin::text,''), support::text, frames_in::text,"
        " faces_usable::text, coalesce(auto_gate,''), created_at::text"
        " FROM video_face_decisions", **kwargs)
    evidence = psql_rows(
        "SELECT e.video_id, e.job_id, e.timestamp_seconds::text, e.image_sha256,"
        " (EXISTS (SELECT 1 FROM performer_reference_images r"
        "          WHERE r.content_sha256 = e.image_sha256))::text"
        " FROM video_face_evidence e", **kwargs)
    jobs = psql_rows(
        "SELECT video_id, job_id, state, source_kind, trigger_mode, frames_dir,"
        " coalesce(model_version,'') FROM video_face_analysis_jobs", **kwargs)
    lookalikes = psql_rows(
        "SELECT performer_id, group_label FROM performer_lookalike_exclusions", **kwargs)
    merges = psql_rows(
        "SELECT alias, canonical FROM performer_merge_journal WHERE undone_at IS NULL", **kwargs)
    proofs = {
        "decision_rows": len(decisions),
        "decision_videos": len({row[0] for row in decisions}),
        "evidence_rows": len(evidence),
        "evidence_videos": len({row[0] for row in evidence}),
        "evidence_rows_without_decision": scalar(
            "SELECT count(*) FROM video_face_evidence e WHERE NOT EXISTS"
            " (SELECT 1 FROM video_face_decisions d WHERE d.video_id = e.video_id)", **kwargs),
        "evidence_rows_in_gallery": sum(1 for row in evidence if row[4] == "true"),
        "analysis_jobs": len(jobs),
        "analysis_job_videos": len({row[0] for row in jobs}),
        "merge_journal_rows": len(merges),
        "lookalike_exclusions": len(lookalikes),
    }
    return {"decisions": decisions, "evidence": evidence, "jobs": jobs,
            "lookalikes": lookalikes, "merges": merges, "proofs": proofs}


def fetch_live_state(film_ids: set[str], performer_ids: set[str], statement_timeout: str,
                     wall_timeout: int) -> dict:
    """Current catalog/cast/decision state for the candidate films, in three light reads."""
    kwargs = {"statement_timeout": statement_timeout, "wall_timeout": wall_timeout}
    films_array, people_array = sql_list(film_ids), sql_list(performer_ids)
    if films_array is None:
        return {"live": {}, "catalog": {}, "linked": set()}
    live = {}
    for row in psql_rows(
            "SELECT s.video_id, coalesce(s.artwork_source,''), coalesce(s.file_path,''),"
            " coalesce(v.playable::text,'-1'),"
            " (SELECT count(*) FROM video_performers p WHERE p.video_id = s.video_id)::text,"
            " (SELECT count(*) FROM video_face_decisions d WHERE d.video_id = s.video_id)::text,"
            " (SELECT count(*) FROM video_face_evidence e WHERE e.video_id = s.video_id)::text,"
            " (SELECT count(*) FROM video_face_analysis_jobs j"
            "   WHERE j.video_id = s.video_id)::text"
            " FROM synced_files s LEFT JOIN videos v ON v.id = s.video_id"
            f" WHERE s.video_id = ANY({films_array})", **kwargs):
        live[row[0]] = {"artwork_source": row[1], "file_path": row[2], "playable": row[3],
                        "cast_rows": int(row[4]), "decision_rows": int(row[5]),
                        "evidence_rows": int(row[6]), "job_rows": int(row[7])}
    catalog = {}
    if people_array:
        for row in psql_rows("SELECT id, active::text FROM performer_catalog"
                             f" WHERE id = ANY({people_array})", **kwargs):
            catalog[row[0]] = row[1] == "true"
    linked: set[frozenset] = set()
    if people_array:
        # Two catalog rows that approved name aliases point at the same normalized name are
        # not proven distinct identities: that pair is reported as ambiguous, never as a
        # contradiction and never as a confirmation.
        for row in psql_rows(
                "SELECT a1.performer_id, a2.performer_id FROM performer_catalog_aliases a1"
                " JOIN performer_catalog_aliases a2"
                "   ON a2.normalized = a1.normalized AND a2.performer_id <> a1.performer_id"
                "  AND a2.approved"
                " WHERE a1.approved"
                f"   AND a1.performer_id = ANY({people_array})"
                f"   AND a2.performer_id = ANY({people_array})"
                " LIMIT 500", **kwargs):
            linked.add(frozenset((row[0], row[1])))
    return {"live": live, "catalog": catalog, "linked": linked}


VIDEO_SIDE_FIELDS = ("level", "reason", "model_version", "threshold", "required_margin",
                     "performer_id", "score", "score_margin", "support", "frames_in",
                     "faces_usable")


def build_rows(rows: list[dict], measured: dict, state: dict, thresholds: Thresholds,
               media: dict, model_version: str,
               retained: dict) -> list[dict]:
    live = state["live"]
    active = {key for key, is_active in state["catalog"].items() if is_active}
    everything = set(state["catalog"])
    alias_targets: dict[str, list[str]] = {}
    for alias, canonical in ((row[0], row[1]) for row in measured["merges"]):
        alias_targets.setdefault(alias, []).append(canonical)
    lookalike_groups = {row[0]: row[1] for row in measured["lookalikes"]}
    decisions = index_decisions(measured["decisions"])
    evidence = index_evidence(measured["evidence"])
    jobs = index_jobs(measured["jobs"])
    has_local_video = media["local_video_files"] > 0
    built = []
    for row in rows:
        video_id = row["video_id"]
        film = live.get(video_id, {})
        jobs_for_film = jobs.get(video_id, [])
        cover = CoverSide(
            video_id=video_id, image_ref=row["image_ref"],
            artwork_source=film.get("artwork_source") or row["source"],
            model_version=model_version, level=row["level"], reason=row["reason"],
            performer_id=row["performer_id"], score=row["score"], margin=row["margin"],
            support=int(row["support"]), films_sharing_image=int(row["films_sharing_image"]),
            independent_evidence=int(row["independent_evidence"]),
            is_evidence_owner=bool(row["is_evidence_owner"]),
            in_lookalike_group=bool(row["in_lookalike_group"]))
        cover = CoverSide(**{**cover.__dict__, "canonical": resolve_canonical(
            cover.performer_id, sorted(active), sorted(everything), alias_targets)})
        record = {key: value for key, value in decisions.get(video_id, {}).items()
                  if key in VIDEO_SIDE_FIELDS}
        video = VideoSide(
            registered=bool(film), local_file=has_local_video,
            frames_retained=any(retained.get(job["job_id"], False) for job in jobs_for_film),
            job_states=tuple(job["state"] for job in jobs_for_film),
            analyzed=bool(record), frames=tuple(evidence.get(video_id, ())),
            cast_present=bool(film.get("cast_rows")), **record)
        video = VideoSide(**{**video.__dict__,
                             "canonical": resolve_canonical(video.performer_id, sorted(active),
                                                            sorted(everything), alias_targets),
                             "alias_linked_to_cover": bool(
                                 video.performer_id and cover.performer_id and
                                 frozenset((video.performer_id, cover.performer_id))
                                 in state["linked"]),
                             "lookalike_with_cover": bool(
                                 video.performer_id and cover.performer_id and
                                 lookalike_groups.get(video.performer_id) and
                                 lookalike_groups.get(video.performer_id)
                                 == lookalike_groups.get(cover.performer_id))})
        built.append({"row": row, "cover": cover, "video": video,
                      "verdict": compare_film(cover, video, thresholds)})
    return built


def index_decisions(rows: list[list[str]]) -> dict:
    fields = ("job_id", "model_version", "threshold", "required_margin", "level",
              "reason", "performer_id", "score", "score_margin", "support", "frames_in",
              "faces_usable", "auto_gate", "created_at")
    built = {}
    for row in rows:
        record = dict(zip(fields, row[1:], strict=True))
        for key in ("threshold", "required_margin", "score", "score_margin"):
            record[key] = float(record[key]) if record[key] else None
        for key in ("support", "frames_in", "faces_usable"):
            record[key] = int(record[key]) if record[key] else None
        for key in ("performer_id", "auto_gate"):
            record[key] = record[key] or None
        built[row[0]] = record
    return built


def index_evidence(rows: list[list[str]]) -> dict:
    index: dict[str, list[FrameRecord]] = {}
    for row in rows:
        index.setdefault(row[0], []).append(FrameRecord(
            timestamp_seconds=float(row[2]) if row[2] else None,
            image_sha256=row[3] or None, gallery_reference=row[4] == "true"))
    return index


def index_jobs(rows: list[list[str]]) -> dict:
    index: dict[str, list[dict]] = {}
    for row in rows:
        index.setdefault(row[0], []).append({"job_id": row[1], "state": row[2],
                                            "source_kind": row[3], "trigger_mode": row[4],
                                            "frames_dir": row[5], "model_version": row[6]})
    return index


def aggregate(built: list[dict], proofs: dict, thresholds: Thresholds, checks: dict,
              media: dict, retained: dict) -> dict:
    categories: collections.Counter = collections.Counter()
    unit_categories: collections.Counter = collections.Counter()
    outcomes: collections.Counter = collections.Counter()
    reasons: collections.Counter = collections.Counter()
    denials: collections.Counter = collections.Counter()
    origins: collections.Counter = collections.Counter()
    for item in built:
        verdict = item["verdict"]
        categories[verdict.category] += 1
        reasons.update(verdict.reasons)
        if verdict.outcome:
            outcomes[verdict.outcome] += 1
        if verdict.category == "not_independent":
            denials.update(verdict.reasons)
        if item["row"]["is_evidence_owner"]:
            unit_categories[verdict.category] += 1
        origins[item["cover"].artwork_source or "absent"] += 1
    comparable = categories["compared"]
    return {
        "schema": "cover-vs-video-2512/aggregate-v1",
        "films_input": len(built),
        "independent_image_units_input": sum(1 for item in built
                                             if item["row"]["is_evidence_owner"]),
        "categories": dict(categories),
        "categories_by_independent_image_unit": dict(unit_categories),
        "outcomes": dict(outcomes),
        "reasons": dict(reasons),
        "independence_denials": dict(denials),
        "cover_origin_distribution": dict(origins),
        "coverage": {"films_comparable": comparable, "films_total": len(built),
                     "ratio": round(comparable / len(built), 6) if built else 0.0,
                     "zero": comparable == 0},
        "thresholds": {field: getattr(thresholds, field) for field in
                       (*THRESHOLD_FIELDS, "declared", "source")},
        "threshold_agreement": checks["threshold_agreement"],
        "existing_video_measurements": proofs,
        "frame_artifacts": {"job_dirs_present": sum(1 for value in retained.values() if value),
                            "job_dirs_total": len(retained)},
        "material": media,
        "live_drift": checks["live_drift"],
        "zero_coverage_causes": zero_coverage_causes(categories, proofs, checks, media, origins,
                                                     retained),
        "integrity_checks": {key: value for key, value in checks.items()
                             if key not in ("live_drift", "threshold_agreement")},
    }


def zero_coverage_causes(categories: dict, proofs: dict, checks: dict, media: dict,
                         origins: dict, retained: dict) -> list[str]:
    """Each leg is a measured fact about why no comparison was possible, not a restatement."""
    if categories.get(VERDICT_COMPARE):
        return []  # coverage was not zero: the question this answers does not arise
    drift = checks["live_drift"]
    films = sum(categories.values())
    causes: list[str] = []
    if proofs.get("evidence_rows_without_decision") == 0:
        causes.append(
            "cohort definition: the group was selected as films without a video_face_decisions "
            f"row, and all {proofs['evidence_rows']} stored video frame crops belong to films that "
            f"have one (exceptions measured: {proofs['evidence_rows_without_decision']})")
    if drift["films_with_existing_decision"] == 0 and drift["films_with_existing_evidence"] == 0:
        causes.append(
            f"live state: of {films} candidate films, {drift['films_with_existing_decision']} "
            f"have a video decision today and {drift['films_with_existing_evidence']} have a "
            f"stored frame crop; {drift['films_with_analysis_job']} ever had an analysis job")
    if checks["frames_retained"] == 0 and retained:
        causes.append(
            f"retention: extracted frame directories are gone for all {len(retained)} recorded "
            f"jobs, so the moments a run once saw cannot be re-derived by listing frames again")
    if proofs.get("videos_with_two_separated_crops") == 0:
        causes.append(
            f"stored crops: the {proofs['crops_recorded']} recorded frame crops cover only "
            f"{proofs['videos_with_crops']} films, at most {proofs['crops_per_video_max']} per "
            f"film, so across the whole library {proofs['videos_with_two_separated_crops']} films "
            f"have {proofs['required_frame_gap_seconds']}s-separated moments certifiable from "
            f"stored bytes - a second sample to compare a cover with cannot be evidenced")
    if media.get("local_video_files") == 0:
        causes.append(
            f"material: the library holds {media['local_video_files']} local video files, so the "
            f"missing measurements could only be produced by downloading video, which this task "
            f"forbids")
    if origins.get("unknown"):
        frame_labels = origins.get("generated_frame", 0) + origins.get("scene_poster", 0)
        causes.append(
            f"provenance: {origins['unknown']} candidate covers carry artwork_source=unknown and "
            f"{frame_labels} carry a frame-derived label, so a video frame could not be certified "
            f"as a different sample from the cover even where both exist")
    return causes


def assert_privacy(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    for pattern in LEAK_PATTERNS:
        if pattern.search(text):
            raise RuntimeError(f"privacy self-check blocked output (pattern {pattern.pattern!r})")
    keys: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                keys.add(str(key))
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(payload)
    offending = sorted(keys & set(BANNED_KEYS))
    if offending:
        raise RuntimeError(f"privacy self-check found unit keys: {offending}")
    if len(text) > 200_000:
        raise RuntimeError("aggregate payload unexpectedly large")


def atomic_write(path: Path, payload: str) -> None:
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=".part-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def collect_ids(rows: list[dict], decisions: dict) -> tuple[set[str], set[str]]:
    films = {row["video_id"] for row in rows}
    people = {row["performer_id"] for row in rows if row.get("performer_id")}
    people |= {row["runner_up_performer_id"] for row in rows if row.get("runner_up_performer_id")}
    people |= {record["performer_id"] for record in decisions.values()
               if record.get("performer_id")}
    return films, people


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="dry-run cover vs video comparison")
    parser.add_argument("--input-dir", default=str(Path.home() / ".local/state/adult-hub"
                                                   "/sface-covers-2512"))
    parser.add_argument("--out-dir", default=str(Path.home() / ".local/state/adult-hub"
                                                 "/cover-vs-video-2512"))
    parser.add_argument("--media-dir", default="/app/adult-hub/media/adult")
    parser.add_argument("--image", default=IMAGE_DEFAULT)
    parser.add_argument("--statement-timeout", default="20s")
    parser.add_argument("--wall-timeout", type=int, default=90)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)

    scan = load_scan(Path(args.input_dir).expanduser())
    if not scan["fingerprint_matches"]:
        raise RuntimeError("candidates.jsonl does not match the READY determinism fingerprint")
    if not scan["schema_clean"]:
        raise RuntimeError(f"candidates carry fields SCHEMA.md does not declare: "
                           f"{scan['undeclared_fields']}")
    summary, ready = scan["summary"], scan["ready"]
    candidates = [row for row in scan["rows"] if row.get("level") == "candidate"]
    limit_applied = bool(args.limit) and len(candidates) > args.limit
    if limit_applied:
        candidates = candidates[:args.limit]
    try:
        live_thresholds = probe_production_thresholds(args.image, args.wall_timeout)
    except Exception:
        live_thresholds = None
    thresholds, agreement = build_thresholds(thresholds_from_artifact(summary.get("settings", {})),
                                             live_thresholds)
    measured = fetch_existing_video_measurements(args.statement_timeout, args.wall_timeout)
    gap = float(thresholds.minimum_frame_gap_seconds) if thresholds.usable else None
    measured["proofs"].update(crop_coverage_proof(measured["evidence"], gap))
    decisions = index_decisions(measured["decisions"])
    film_ids, people_ids = collect_ids(candidates, decisions)
    state = fetch_live_state(film_ids, people_ids, args.statement_timeout, args.wall_timeout)
    jobs = index_jobs(measured["jobs"])
    retained = {job["job_id"]: dir_has_frames(job["frames_dir"])
                for entries in jobs.values() for job in entries}
    media = media_probe(Path(args.media_dir).expanduser())
    built = build_rows(candidates, measured, state, thresholds, media,
                       ready.get("model_version", ""), retained)
    live = state["live"]
    categories = collections.Counter(item["verdict"].category for item in built)
    checks = {
        "ready_status_verified": ready.get("status") == "verified",
        "determinism_fingerprint_matches": scan["fingerprint_matches"],
        "schema_declares_every_field": scan["schema_clean"],
        "candidate_count_matches_summary": (
            not limit_applied
            and len(candidates) == summary.get("levels", {}).get("candidate")),
        "limit_applied": limit_applied,
        "one_row_per_film": len({row["video_id"] for row in candidates}) == len(candidates),
        "cover_support_never_exceeds_one": all(int(row["support"]) <= 1 for row in candidates),
        "unique_image_units_are_owners":
            len({row["image_ref"] for row in candidates})
            == sum(1 for row in candidates if row["is_evidence_owner"]),
        "every_film_classified_once": sum(categories.values()) == len(candidates),
        "categories_are_known": set(categories) <= KNOWN_CATEGORIES,
        "verdict_only_when_comparable": all(
            item["verdict"].outcome is None or item["verdict"].comparable for item in built),
        "no_verdict_for_uncompared_film": all(
            item["verdict"].outcome is not None or not item["verdict"].comparable
            for item in built),
        "frames_retained": sum(1 for value in retained.values() if value),
        "threshold_agreement": agreement,
        "live_drift": {
            "films_with_row": len(live),
            "films_with_existing_decision": sum(1 for row in live.values()
                                                if row["decision_rows"]),
            "films_with_existing_evidence": sum(1 for row in live.values()
                                                if row["evidence_rows"]),
            "films_with_analysis_job": sum(1 for row in live.values() if row["job_rows"]),
            "films_with_cast": sum(1 for row in live.values() if row["cast_rows"]),
            "films_playable": sum(1 for row in live.values() if row["playable"] == "1"),
        },
    }
    payload = aggregate(built, measured["proofs"], thresholds, checks, media, retained)
    assert_privacy(payload)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if not args.no_write:
        out_dir = Path(args.out_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(out_dir / "summary.json", text + "\n")
        atomic_write(out_dir / "READY", json.dumps({
            "scan": "cover-vs-video-2512", "status": "verified",
            "films_input": payload["films_input"],
            "coverage_zero": payload["coverage"]["zero"],
            "summary_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "note": "aggregate only; no unit records, no writes outside this directory"},
            sort_keys=True) + "\n")
    print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
